---
name: dev-step-gate
description: >-
  Enforces the strict step quality gate for Albion Market Platform development:
  pre-flight checks, co-developed unit/integration tests, ruff check/format,
  mypy, pytest coverage, Alembic reversibility, mandatory read-only
  code-reviewer subagent approval, and PROGRESS.md update. Use this skill at
  the start and end of every implementation step or stage.
---

# Development Step Quality Gate

Use Windows PowerShell 5.1 syntax (`;` instead of `&&`, check `$LASTEXITCODE`). Always execute inside the project `.venv` once created.

## Steps

### 1. Pre-flight Check (Before Editing)
1. Verify the active Git branch is `dev` (`git branch --show-current`) and inspect `git status -s`.
2. Read the current stage and open items in `PROGRESS.md`.
3. Run baseline checks:
   ```powershell
   ruff check app tests; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
   pytest tests/unit -q; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
   ```
   If baseline fails unexpectedly, fix or report it before adding new feature work.

### 2. Implement + Write Tests Together
- Keep changes minimal and strictly aligned with `ARCHITECTURE.md` and `GEMINI.md` layer rules.
- Every new function/module in `app/core/` or `app/schemas/` requires unit tests (positive, negative, and boundary cases).
- Every repository/API/worker change requires integration tests against `albion_db_test` (using `db_session` `SAVEPOINT` rollback from `tests/conftest.py`).
- At the end of each stage, add `tests/integration/test_stageN_regressions.py` covering the stage's end-to-end flow.

### 3. Verification Gate (After Editing)
Ensure local `postgres` and `nats` containers are running before running the full `pytest` suite:
```powershell
docker compose up -d postgres nats
```
Run all applicable checks and confirm exit code `0`:
```powershell
ruff check app tests; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
ruff format --check app tests; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
mypy app; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
pytest tests/unit -q; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
pytest --cov=app --cov-report=term-missing; if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
```
- Expand the `mypy` target list as new fully typed packages are added (e.g., `app/repositories`, `app/services`, `app/infra`, `app/api`, `app/workers`).
- If any Alembic migration or ORM model changed, follow `.agents/skills/db-migration/SKILL.md` to verify `upgrade head` -> `downgrade -1` -> `upgrade head` against `albion_db_test`.

### 4. Mandatory Read-Only Code Review
1. Follow `.agents/skills/code-reviewer/SKILL.md` to define (if not already defined in the current conversation) and invoke the read-only `code-reviewer` subagent.
2. Provide `git status`, `git diff`, and the list of newly created files plus the step's goal.
3. Wait for the reviewer's structured verdict.
4. If `VERDICT: REQUEST_CHANGES`:
   - Fix **every** `BLOCKER` and `HIGH` issue (consider `MEDIUM` when clean and scoped).
   - Re-run Step 3 (Verification Gate).
   - Re-send the updated diff to the same `code-reviewer` subagent via `send_message` until `VERDICT: APPROVE`.

### 5. Update Progress, Commit & Report
1. Update `PROGRESS.md`: mark completed checkboxes, record new architectural decisions in the Decision Log, and note the exact next task.
2. Verify `git status -s` contains no secrets, `.env`, or `.venv/`, commit verified changes to `dev`, and push to `origin dev`.
3. Give a concise summary of what changed, what tests/checks ran (with counts), and the reviewer verdict.
