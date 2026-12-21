# PROGRESS — Albion Market Platform

## Как продолжить разработку в новом чате

Скопируй и отправь в новом чате разработки:

> Прочитай `GEMINI.md`, `ARCHITECTURE.md` и `PROGRESS.md`. Строго соблюдай правила из `GEMINI.md` и скилл `.agents/skills/dev-step-gate/SKILL.md` (pre-flight, тесты, `ruff check`, `ruff format --check`, `mypy`, `pytest --cov`, обязательный read-only субагент `code-reviewer` на каждом шаге). Начинаем **Этап 0**.

---

## Журнал принятых решений (Decision Log)

| Дата | Решение | Обоснование |
| :--- | :--- | :--- |
| 2026-12-21 | Монорепозиторий в `c:\Users\daniil\Desktop\projects\albion` | Общие контракты, миграции, один `docker-compose.yml` на VPS; отдельный форк `albiondata-client` вынести позже в свой репо |
| 2026-12-21 | Стек: **Python 3.11+ (`asyncio`)**, FastAPI, PostgreSQL 16 + SQLAlchemy 2.0 + Alembic, локальный NATS, `aiogram 3.x` | Быстрый старт и удобный перенос существующих скриптов/табличной математики |
| 2026-12-21 | Один игровой сервер из `.env` (`ALBION_SERVER=europe` по умолчанию) | Проще схема БД, меньше нагрузка и расход диска на VPS |
| 2026-12-21 | Строгий Quality Gate: `ruff check` + `ruff format --check` + `mypy --strict` + `pytest --cov` + AST-тесты слоёв + обратимость Alembic + read-only `code-reviewer` субагент | Адаптация лучших практик из `DaniiilPA/deadlock_backend` |
| 2026-12-21 | `location_id` храним как `VARCHAR(32)` (не `INTEGER`) | Проверено в `ao-data/albiondata-client/lib/market.go`: `LocationId` — строка с ведущими нулями (напр., `"0007"`) |
| 2026-12-21 | Без жёсткого FK `market_orders.item_id -> items` | Новые предметы после патчей Albion не должны ронять ингест |
| 2026-12-21 | Перебитие: **любая** разница от `1` серебра; количество предметов у конкурента **не имеет значения** (`>= 1`) | Прямое требование для торговли рунами, душами, реликами, артефактами |
| 2026-12-21 | Свои ордера: проектируем `POST /<INGEST_SECRET>/myorders.ingest` под будущий мини-форк `albiondata-client` (`opAuctionGetMyOpenRequests` / `Offers` / `Auctions`) + ручной/REST fallback | В стоковом `albiondata-client` «Мои ордера» не пересылаются, но опкоды в `client/operations.go` уже есть |
| 2026-12-21 | Уведомления (`tg-notifier`) — **в последнюю очередь MVP** (Этап 5) | Сначала надёжное ядро сбора данных, Read API и движок перебитий |
| 2026-12-21 | `app/core/math_engine/` зарезервирован пустым чистым пакетом | Существующие скрипты и таблицы с математикой будут перенесены позже (Этап 6) |
| 2026-12-21 | Референс `DaniiilPA/HShelper` недоступен публично (HTTP 404) | При желании дополнительные правила/тулзы оттуда можно дописать вручную в `GEMINI.md` и `.agents/skills/` |
| 2026-12-21 | Git-воркфлоу: ветки `main` + `dev` на `https://github.com/DaniiilPA/AODP_NEWGEN.git` | Активная разработка ведётся в `dev`; `main` хранит стабильные вехи; коммит и пуш в `origin/dev` после прохождения Quality Gate |
| 2026-12-21 | Live AODP NATS (Europe): `UnitPriceSilver` — **уже целое серебро** (не `×10000`), `LocationId` — **`int`** (напр., `2004`), `marketorders.deduped` — одиночный JSON-объект, `markethistories.deduped` — `.NET ticks` | Проверено живыми фикстурами Stage 0 (`tests/fixtures/nats_marketorders_deduped.json`, `nats_markethistories_deduped.json`) |
| 2026-12-21 | Масштаб цен зависит от источника: `aodp_nats` = **целое серебро (`÷ 1`)**, `my_client` (HTTP `-i` / `myorders.ingest`) = **`÷ 10000`**; в HTTP `markethistories.ingest` приходит только `AlbionId` без `AlbionIdString` | Проверено живыми фикстурами `http_marketorders_ingest.json` и `http_markethistories_ingest.json` (`albiondata-client.exe -i`). В Этапе 1 нужно сохранять `albion_index` в таблице `items` для резолва `AlbionId -> unique_name` |
| 2026-12-21 | Схема каталога по живым `ao-bin-dumps`: `location_id VARCHAR(64)` (строка, макс. длина в `world.txt` = 38), `locations.name` **не** `UNIQUE` (1104 уникальных из 1427), `items.albion_index INTEGER UNIQUE NULL` с освобождением конфликтов при свопах; порт хоста Postgres `127.0.0.1:5433` | Проверено на живых `world.txt` / `items.json`; порт `5432` на хосте занят сторонним контейнером `auth_postgres` (внутри Compose остаётся `postgres:5432`) |
| 2026-12-21 | В PK `market_histories` добавлен `timescale SMALLINT NOT NULL DEFAULT 0` (миграция `a7e2b91c4d30`) | Живые фикстуры Stage 0 показали одинаковый `bucket_timestamp` `2026-12-21T18:00:00Z` при разных гранулярностях (`Timescale=2` 6h в NATS и `Timescale=0` 1h в HTTP `-i`); храним все бакеты без взаимной перезаписи |

---

## Этапы реализации

### Каркас и документация (Foundation) — Готово ✅
- [x] `GEMINI.md` — правила проекта, матрица слоёв, обязательный Step Quality Gate.
- [x] `.agents/skills/dev-step-gate/SKILL.md`
- [x] `.agents/skills/code-reviewer/SKILL.md`
- [x] `.agents/skills/db-migration/SKILL.md`
- [x] `.agents/skills/aodp-contracts/SKILL.md`
- [x] `ARCHITECTURE.md` и `PROGRESS.md`
- [x] `pyproject.toml` (`pytest`, `ruff check/format`, `mypy --strict`), `requirements.txt`, `requirements-dev.txt`, `.env.example`, `.gitignore`, `.dockerignore`
- [x] Скелет пакетов `app/*` (`config.py`, `exceptions.py`, `math_engine/__init__.py`)
- [x] `tests/conftest.py` (`_test` guard + `SAVEPOINT` rollback), `tests/unit/test_architecture_layers.py`, `tests/unit/test_config_and_exceptions.py`
- [x] Git-репозиторий инициализирован (ветки `main` и `dev`, remote `https://github.com/DaniiilPA/AODP_NEWGEN.git`), каркас запушен в обе ветки.

---

### Этап 0 — Окружение и разведка реальных пакетов AODP — Готово ✅
- [x] Создать `.venv`, установить `requirements.txt` и `requirements-dev.txt`.
- [x] Прогнать базовый Quality Gate: `ruff check app tests scripts`, `ruff format --check app tests scripts`, `mypy app/core app/schemas scripts/probe_aodp.py`, `pytest tests/unit -q`, `pytest --cov=app` (`26 passed`, **100%** покрытие `app/`).
- [x] Написать `scripts/probe_aodp.py` (NATS-пробер + локальный HTTP `-i` приёмник) с unit-тестами `tests/unit/test_probe_aodp.py`. Подключиться к `nats.albion-online-data.com:34222` (Europe) и сохранить реальные JSON из `marketorders.deduped` (3 шт.) и `markethistories.deduped` (3 шт.) в `tests/fixtures/`. *(`goldprices.deduped` за 45s + 90s дал 0 сообщений — фикстура не подделывалась.)*
- [x] Проверить реальный HTTP POST от `albiondata-client.exe -i "http://127.0.0.1:8080/test-local-ingest-secret"` и сохранить живые образцы `http_marketorders_ingest.json` и `http_markethistories_ingest.json` в `tests/fixtures/`.
- [x] Зафиксировать точные коэффициенты масштабирования `UnitPriceSilver`/`SilverAmount` (`NATS = ÷ 1`, `HTTP -i = ÷ 10000`) и таблицу отличий в `.agents/skills/aodp-contracts/SKILL.md`.
- [x] Пройти `code-reviewer` (`VERDICT: APPROVE`).

---

### Этап 1 — Docker Compose, PostgreSQL, Alembic и справочники (`ao-bin-dumps`) — Готово ✅
- [x] `Dockerfile` и `docker-compose.yml` (`postgres:16-alpine` на `127.0.0.1:5433`, `nats:2-alpine` на `127.0.0.1:4222/8222`, `api`, `ingestor`, `watcher`, профиль `prod` с `caddy`, параметризованный `.env`).
- [x] `alembic.ini`, `alembic/env.py`, `app/db/base.py`, `app/db/session.py`, ORM-модели (`items` с `albion_index`, `locations` с `VARCHAR(64)` и неуникальным `name`, `market_orders` без FK на `items`, `market_histories`, `gold_prices`, `tracked_orders` с partial unique index `uq_tracked_orders_my_order_id`).
- [x] Первая миграция `45c677a7e843_initial_schema.py` + проверка обратимости (`upgrade head -> downgrade -1 -> upgrade head`) на `albion_db_test`.
- [x] `app/core/catalog_parser.py`, `app/infra/dumps_fetcher.py`, `app/repositories/catalog_repo.py` (с защитой от свопов `albion_index`), `app/services/catalog_service.py`, `scripts/sync_catalog.py`.
- [x] Тесты: `test_catalog_parsing.py`, `test_db_smoke.py`, `test_stage1_regressions.py` (`41 passed`, **86%** покрытие `app/`) + `Stage 1 Code Reviewer` (`VERDICT: APPROVE`).

---

### Этап 2 — Ядро сбора данных (`market-ingestor` + приватный HTTP `-i` + локальный NATS) — Готово ✅
- [x] `app/schemas/aodp.py` и `app/schemas/events.py` (включая `timescale` в `HistoryUpsertedEvent`).
- [x] `app/core/normalization.py` (масштаб `aodp_nats` `÷ 1` vs `my_client` `÷ 10000`, `location_id` как `VARCHAR(64)` с ведущими нулями, `.NET ticks` -> UTC, `AlbionId` резолвер, отсев мусора) + unit-тесты на всех 4 реальных фикстурах Этапа 0.
- [x] `app/infra/nats_bus.py` (`EventBus` Protocol + `NatsEventBus` с защитой `publish` + `NullEventBus` + `FakeEventBus` в `conftest.py`).
- [x] `app/infra/aodp_nats_client.py` (подписка на `.deduped`, авто-реконнект, изоляция битых JSON и ошибок коллбэков).
- [x] `app/repositories/market_repo.py` (батч-`UPSERT`, отсортированный по PK против deadlock `40P01`, `timescale` в PK `market_histories`, TTL-чистка) + обратимая миграция `a7e2b91c4d30`.
- [x] `app/services/ingest_service.py` (общий пайплайн + публикация событий после commit).
- [x] `app/main.py`, `app/api/dependencies.py`, `app/api/health.py`, `app/api/ingest.py` (`/<INGEST_SECRET>/marketorders.ingest`, `markethistories.ingest`, `goldprices.ingest`, `myorders.ingest` с байтовым `hmac.compare_digest` и лимитом размера тела; `--no-access-log` в `Dockerfile`).
- [x] `app/workers/nats_ingestor.py` (24/7 воркер + безопасный порядок shutdown + периодическая TTL-чистка).
- [x] Тесты: `test_normalization.py`, `test_nats_ingestor_and_client.py`, `test_ingest_api.py`, `test_stage2_regressions.py` (`69 passed`, **88%** покрытие `app/`) + `Stage 2 Code Reviewer` (`VERDICT: APPROVE`).

---

### Этап 3 — Read API и проверка площадки `math_engine/` — Готово ✅
- [x] `app/schemas/market.py`, `app/services/market_service.py`, `app/api/market.py`: `GET /api/v1/market/orderbook` (сортировка + расчёт `best_sell`, `best_buy`, `spread`), `GET /api/v1/market/history` (фильтр `timescale` `0..32767` + UTC-нормализация `since`), `GET /api/v1/market/stats` (единый агрегирующий `SELECT` по `market_orders`).
- [x] Тесты: `test_market_api.py`, `test_openapi_contracts.py`, `test_stage3_regressions.py` (`73 passed`, **88%** покрытие `app/`, с `freezegun`) + `Stage 3 Code Reviewer` (`VERDICT: APPROVE`).

---

### Этап 4 — Движок отслеживания перебитий (`order-watcher`) — Готово ✅
- [x] `app/core/outbid_rules.py` (перебитие на `>= 1` серебро, любой объём конкурента `>= 1`, правила качества Buy/Sell, исключение `my_order_id`, антиспам, эскалация и `muted_until`).
- [x] `app/schemas/tracking.py`, `app/repositories/tracking_repo.py`, `app/services/order_watcher_service.py` (commit-safe `PendingCacheUpdate`, in-memory кэш, обновление по `albion.tracked.changed`, учёт `skipped` при несовпадении `auction_type`).
- [x] `app/api/tracked_orders.py` (CRUD `/api/v1/tracked-orders` со строгой типизацией фильтров + подключение `POST /<INGEST_SECRET>/myorders.ingest` к `tracked_orders` с сохранением `manual`-ордеров при `IsFullSnapshot=True`).
- [x] `app/workers/order_watcher.py` (подписка до прогрева кэша -> `albion.order.upserted` -> `albion.alert.outbid`, без удержания закрытых сессий).
- [x] Тесты: `test_outbid_rules.py` (24 теста + `freezegun`), `test_order_watcher_worker.py` (включая сбой `commit()`), `test_tracked_orders_api.py`, `test_stage4_regressions.py` (`102 passed`, **87%** покрытие `app/`, `outbid_rules.py` **100%**) + `Stage 4 Code Reviewer` (`VERDICT: APPROVE`).

---

### Этап 5 — Telegram-уведомитель (`tg-notifier`) и деплой на VPS *(последняя очередь MVP)*
- [ ] `app/workers/tg_notifier.py` (`aiogram 3.x`: алерты по `albion.alert.outbid`, inline-кнопки `Обновить цену` / `Мьют` / `Завершить`, строгий фильтр `TELEGRAM_ALLOWED_CHAT_ID`).
- [ ] `Caddyfile`, prod-профиль в `docker-compose.yml`, `README.md` с инструкцией деплоя на VPS.
- [ ] Тесты: `test_tg_formatting.py`, `test_stage5_regressions.py` + `code-reviewer`.

---

### Этап 6 — Post-MVP (расширения)
- [ ] Перенос существующих скриптов и табличной математики пользователя в `app/core/math_engine/`.
- [ ] Отдельный мини-форк `albiondata-client` (~50 строк Go) для перехвата `opAuctionGetMyOpenRequests` / `Offers` / `Auctions` и отправки снапшотов в `POST /<INGEST_SECRET>/myorders.ingest`.
- [ ] Дополнительные каналы уведомлений (Discord / Web Push) и/или Web UI для второго монитора.
