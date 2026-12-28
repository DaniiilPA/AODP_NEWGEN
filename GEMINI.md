# Albion Market Platform — Workspace Rules

## Project Overview

Modular **Python 3.11+** monorepo for collecting, storing, and analyzing **Albion Online** market data on a single VPS via `docker-compose`.

- **Stack:** Python 3.11+, `asyncio`, FastAPI + Uvicorn, PostgreSQL 16 + SQLAlchemy 2.0 (`asyncpg`) + Alembic, local NATS (`nats:2-alpine`) + `nats-py`, `aiogram 3.x` (notifications implemented last), Pydantic v2 + `pydantic-settings`, Docker Compose + Caddy (prod profile).
- **Region:** Single game server configured via `.env` (`ALBION_SERVER=europe` by default; supports `europe | west | east`).
- **Core Goal:** 24/7 ingestion from public AODP NATS + private targeted updates from `albiondata-client -i`, clean extensible `app/core/math_engine/` for future profitability/crafting math, real-time undercut detection (`order-watcher`), and Telegram alerts (`tg-notifier`, Stage 5).
- **Status & Roadmap:** Always read `PROGRESS.md` and `ARCHITECTURE.md` before starting a new stage.

## Monorepo Layout

```text
albion/
├── GEMINI.md
├── ARCHITECTURE.md
├── PROGRESS.md
├── pyproject.toml
├── requirements.txt
├── requirements-dev.txt
├── .env.example
├── .agents/skills/
│   ├── dev-step-gate/SKILL.md
│   ├── code-reviewer/SKILL.md
│   ├── db-migration/SKILL.md
│   └── aodp-contracts/SKILL.md
├── app/
│   ├── core/               # Pure domain logic, config, exceptions, math_engine/
│   ├── schemas/            # Pydantic v2 DTOs (AODP, events, API contracts)
│   ├── db/                 # SQLAlchemy session and ORM models (app/db/models/)
│   ├── repositories/       # All SQLAlchemy queries & PostgreSQL UPSERTs
│   ├── services/           # Business use-cases orchestrating core, repos, infra
│   ├── infra/              # External I/O: AODP NATS, local EventBus, ao-bin-dumps
│   ├── api/                # FastAPI routers (health, ingest, market, tracked_orders)
│   └── workers/            # Background processes (nats_ingestor, order_watcher, tg_notifier)
├── scripts/                # CLI scripts (probe_aodp.py, sync_catalog.py)
└── tests/
    ├── conftest.py
    ├── fixtures/           # Captured real AODP JSON payloads
    ├── unit/               # Fast isolated tests + AST layer checks
    └── integration/        # PostgreSQL (*_test) tests with SAVEPOINT rollback
```

## Strict Layer Dependency Rules

Enforced automatically by `tests/unit/test_architecture_layers.py`. Never bypass these rules.

| Layer | Allowed | Forbidden |
| :--- | :--- | :--- |
| `app/core/` | stdlib, `pydantic_settings`, `decimal` (`jwt` only in `app/core/security.py`) | `fastapi`, `starlette`, `sqlalchemy`, `aiogram`, `nats`, `httpx`, `jinja2`, `app.api`, `app.services`, `app.repositories`, `app.db`, `app.workers`, `app.infra` (`jwt` also forbidden in `app/core/math_engine/`) |
| `app/schemas/` | stdlib, `pydantic` | `fastapi`, `starlette`, `sqlalchemy`, `aiogram`, `nats`, `jinja2`, `jwt`, `app.api`, `app.services`, `app.repositories`, `app.db`, `app.workers`, `app.infra`; mutable defaults (`= []`, `= {}`, `= set()`) |
| `app/repositories/` | `sqlalchemy`, `app.db`, `app.core`, `app.schemas` | `fastapi`, `starlette`, `aiogram`, `nats`, `jinja2`, `jwt`, `app.api`, `app.services`, `app.workers`, `app.infra` |
| `app/services/` | `app.core`, `app.schemas`, `app.repositories`, `app.infra` (via protocols/interfaces) | `fastapi`, `starlette`, `aiogram`, `jinja2`, `app.api`, `app.workers` |
| `app/api/` | `fastapi`, `app.services`, `app.schemas`, `app.core`, `app.db.session` (`jinja2` with `autoescape=True` only for dashboard HTML) | direct `sqlalchemy.select`, `insert`, `update`, `delete`, `text`, `desc`, `func`; Jinja2 `autoescape=False` |
| `app/workers/` | `app.services`, `app.infra`, `app.schemas`, `app.core`, `app.db.session` (`aiogram` only in `app/workers/tg/` and `tg_notifier.py`) | direct `sqlalchemy.select`, `insert`, `update`, `delete`, `text`, `desc`, `func`; `jinja2`, `jwt` |
| All `app/` | — | top-level `logging.basicConfig()` (only inside `__main__` or lifespan); `jinja2` `autoescape=False` |

## Domain & Safety Invariants

1. **Test DB Safety:** Never run `pytest` integration tests or Alembic commands against any database whose name does NOT end with `_test` (e.g., `albion_db_test`).
2. **`location_id` is a STRING (`VARCHAR(64)`):** In `ao-data/albiondata-client` and `ao-bin-dumps/formatted/world.txt`, `LocationId` preserves leading zeros (e.g., `"0007"` for Thetford, `"3005"` for Caerleon, `"3003"` for Black Market) and can be up to 38+ chars. Never cast or store it as an integer.
3. **Resilient Ingestion:** `market_orders.item_id` MUST NOT have a strict foreign key to `items`, so new items introduced by game patches never crash market ingestion. Malformed JSON payloads from NATS must be logged and skipped without crashing the consumer.
4. **Price Normalization:** Verify `UnitPriceSilver` scaling against live Stage 0 fixtures before locking normalization logic in `app/core/normalization.py`. Store normalized whole-silver `BIGINT` values in `market_orders.unit_price`.
5. **Undercut Sensitivity:** Alert on **ANY** price undercut (`>= 1` silver: `competitor.unit_price > my_price` for buy/`request`, `competitor.unit_price < my_price` for sell/`offer` with matching quality rules). Competitor item quantity does **NOT** matter (any `amount >= 1` triggers). Exclude the user's own order when `my_order_id` is known.
6. **Own-Order Auto-Sync:** Design ingestion around private endpoint `POST /<INGEST_SECRET>/myorders.ingest` (future tiny fork of `albiondata-client` hooking `opAuctionGetMyOpenRequests` / `opAuctionGetMyOpenOffers` / `opAuctionGetMyOpenAuctions`), while keeping manual/REST CRUD fallback so `order-watcher` works before the Go fork exists.
7. **Security & Auth:** Validate client ingest tokens (`INGEST_SECRETS` / fallback `INGEST_SECRET`) using `hmac.compare_digest`. Never log tokens, passwords, secrets, or full secret ingest URLs. Enforce HTTP request body size limits on ingest endpoints. Expose only approved routes (`/*.ingest`, `/health`, and authenticated `/login`, `/dashboard*`, `/static/*`, `/api/v1/auth/*`, `/api/v1/math/*`) in Caddy/prod (keep `/docs`, `/openapi.json`, and internal `/api/v1/*` blocked with `404`). Restrict Telegram bot access strictly to `TELEGRAM_ALLOWED_CHAT_IDS`. For Web UI Auth: hash passwords with `scrypt`, store refresh tokens only as SHA-256 hashes with rotation + family revocation on reuse, deliver tokens in `HttpOnly` + `SameSite` cookies (`Secure` in prod), enforce CSRF checks on state-changing routes and rate-limit `/login`, forbid default `JWT_SECRET_KEY` in `ENV=prod`, and never render untrusted DB/AODP strings via raw `innerHTML` (prevent XSS).
8. **Math Engine & 1 GB VPS Hygiene:** Keep `app/core/math_engine/` pure using `Decimal`/integer silver (no float rounding drift). Write AODP REST fallback snapshots only to `aodp_price_snapshots` (never into `market_orders`), enforce URL chunking (`<= 2500` chars) and cooldowns, filter outlier/garbage buy orders without injecting fake zeroes, stream large game dumps (`items.xml` via `iterparse` + `elem.clear()`, `< 25 MB` RAM), and apply TTL cleanup to `aodp_price_snapshots` and expired/revoked `refresh_tokens`.
9. **Configuration & Shell:** Read all settings via `app/core/config.py`. On Windows PowerShell 5.1, never use `&&` or `||` — chain commands with `;` and check `$LASTEXITCODE`.

## Mandatory Step Quality Gate (Strict Mode)

Follow `.agents/skills/dev-step-gate/SKILL.md` on **every** step/stage before declaring completion:

1. **Pre-flight (before edits):** Run `ruff check app tests` and `pytest tests/unit -q` to confirm a green baseline.
2. **Implement + Test together:**
   - Pure logic (`app/core/`, `app/schemas/`) -> unit tests covering edge cases (`+1`, `==`, `-1`, quality `1..5`, `source=my_client` vs `aodp_nats`, malformed payloads).
   - DB / API / NATS -> integration tests against `albion_db_test` using `SAVEPOINT` rollback.
   - Completed stage -> regression suite `tests/integration/test_stageN_regressions.py`.
3. **Verification Gate (after edits):**
   - `ruff check app tests`
   - `ruff format --check app tests`
   - `mypy app`
   - `pytest tests/unit -q`
   - `pytest --cov=app --cov-report=term-missing`
   - If DB schema changed: run `alembic upgrade head`, `alembic downgrade -1`, `alembic upgrade head` strictly against `albion_db_test` (see `.agents/skills/db-migration/SKILL.md`).
4. **Mandatory Code Reviewer Subagent:**
   - Before marking a step/stage done, spawn a read-only `code-reviewer` subagent (`EnableWriteTools=false`) following `.agents/skills/code-reviewer/SKILL.md`.
   - Pass `git diff` and the list of changed files.
   - Fix **all** `BLOCKER` and `HIGH` findings, re-run the Verification Gate, and obtain `VERDICT: APPROVE`.
5. **Update `PROGRESS.md`:** Check off completed tasks and log any new architectural decisions.

## Git Workflow

- **Remote:** `https://github.com/DaniiilPA/AODP_NEWGEN.git`
- **Branches:** `main` (stable milestones) and `dev` (active development).
- **Active branch:** Always verify the current branch is `dev` before making changes; never commit day-to-day work directly to `main`.
- **Commit & push:** After passing the Step Quality Gate (including `code-reviewer` `VERDICT: APPROVE` and updating `PROGRESS.md`), commit with a concise message and push to `origin dev`. Never commit `.env`, secrets, or `.venv/`.

## Available Project Skills

- `.agents/skills/dev-step-gate/SKILL.md` — full step execution & quality gate runbook.
- `.agents/skills/code-reviewer/SKILL.md` — read-only reviewer subagent template & project audit checklist.
- `.agents/skills/db-migration/SKILL.md` — safe Alembic migration workflow for PowerShell & `albion_db_test`.
- `.agents/skills/aodp-contracts/SKILL.md` — AODP NATS URLs, `-i` HTTP POST schemas, `ao-bin-dumps` URLs, and `myorders.ingest` contract.
