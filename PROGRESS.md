# PROGRESS — Albion Market Platform

## Как продолжить разработку в новом чате

Скопируй и отправь в новом чате разработки:

> Прочитай `GEMINI.md`, `ARCHITECTURE.md` и `PROGRESS.md`. Строго соблюдай правила из `GEMINI.md` и скилл `.agents/skills/dev-step-gate/SKILL.md`. Этапы 0–5 завершены (MVP готов к деплою на VPS). Следующий шаг — **Этап 6** (отдельный мини-форк `albiondata-client` на Go под `POST /<token>/myorders.ingest`).

---

## Журнал принятых решений (Decision Log)

| Дата | Решение | Обоснование |
| :--- | :--- | :--- |
| 2026-12-21 | Монорепозиторий в `c:\Users\daniil\Desktop\projects\albion` | Общие контракты, миграции, один `docker-compose.yml` на VPS; мини-форк `albiondata-client` ведётся отдельно (Этап 6) |
| 2026-12-21 | Стек: **Python 3.11+ (`asyncio`)**, FastAPI, PostgreSQL 16 + SQLAlchemy 2.0 + Alembic, локальный NATS, `aiogram 3.x` | Быстрый старт и надёжная асинхронная архитектура |
| 2026-12-21 | Один игровой сервер из `.env` (`ALBION_SERVER=europe` по умолчанию) | Проще схема БД, меньше нагрузка и расход диска на VPS |
| 2026-12-21 | Строгий Quality Gate: `ruff check` + `ruff format --check` + `mypy --strict` + `pytest --cov` + AST-тесты слоёв + обратимость Alembic + read-only `code-reviewer` субагент | Адаптация лучших практик из `DaniiilPA/deadlock_backend` |
| 2026-12-21 | `location_id` храним как `VARCHAR(64)` (не `INTEGER`) | Проверено в `albiondata-client/lib/market.go` и `ao-bin-dumps/formatted/world.txt` (ведущие нули + макс. длина 38) |
| 2026-12-21 | Без жёсткого FK `market_orders.item_id -> items` | Новые предметы после патчей Albion не должны ронять ингест |
| 2026-12-21 | Перебитие: **любая** разница от `1` серебра; количество предметов у конкурента **не имеет значения** (`>= 1`) | Прямое требование для торговли рунами, душами, реликами, артефактами |
| 2026-12-21 | Live AODP NATS (Europe): `UnitPriceSilver` — **целое серебро (`÷ 1`)**, HTTP `-i` / `myorders.ingest` — **`÷ 10000`**; `market_histories` имеет `timescale` в PK | Проверено живыми фикстурами Stage 0 (`tests/fixtures/`) |
| 2026-12-21 | Git-воркфлоу: ветки `main` + `dev` на `https://github.com/DaniiilPA/AODP_NEWGEN.git` | Активная разработка в `dev`; коммит и пуш в `origin/dev` после Quality Gate |
| 2026-12-22 | **Командная модель:** общий пул аккаунтов и ордеров (`tracked_orders`), **2 клиента `-i`** (`INGEST_SECRETS`), **личные чаты обоим** (`TELEGRAM_ALLOWED_CHAT_IDS`) | Оба игрока пользуются общими и разными аккаунтами, друг другу не перебивают; все алерты уходят обоим в личку |
| 2026-12-22 | **Синхронизация карточек (`tracked_order_alerts`):** храним `(tracked_order_id, chat_id, message_id)` в БД | Редактирование и удаление алерта синхронно в обоих чатах, переживает рестарт контейнера |
| 2026-12-22 | **Повторные перебития (`tracked_order_competitors`):** редактируем **одно** сообщение с `Перебито уже N раз` и топ-5 ордеров конкурентов выше цены | Учёт новых конкурентов (даже по той же цене) без спама и без двойного счёта повторов из NATS |
| 2026-12-22 | **Закрытие алерта:** авто по `albion.tracked.resolved` (при переставлении/закрытии в `myorders.ingest`) или кнопками — **удаляем карточку** (фоллбэк `edit -> ✅ Закрыто` если >48ч) | Чат работает как чистый список актуальных перебитий |
| 2026-12-22 | **Без кнопок мьюта** на карточках перебитий | По запросу пользователя: кнопки только `[✅ Переставил +1]`, `[Своя цена]`, `[❌ Не отслеживать]`, `[🗑 Завершить]` |
| 2026-12-22 | **Два уровня игнора:** `tracked_orders.status = 'ignored'` + `ignored_items (item_id, location_id)` | Выкинутые ордера/предметы не воскрешаются при следующем авто-синке |
| 2026-12-22 | **Скоуп снапшота `myorders.ingest`:** строго `(character_name, location_id, auction_type)` включая пустой `Orders: []` | Обход 5 городов и нескольких аккаунтов не закрывает ордера других городов/персонажей |
| 2026-12-22 | **TTL-чистка диска + защита VPS:** `market_orders` 48ч, `market_histories` 14д (1h/6h) / 60д (24h), `gold_prices` 90д, `done` ордера 30д, ротация Docker-логов; Caddy пускает наружу только `/*.ingest` и `/health` | Стабильный размер диска и отсутствие открытого API/Swagger в интернете |

---

## Этапы реализации

### Каркас и документация (Foundation) — Готово ✅
- [x] `GEMINI.md`, `.agents/skills/{dev-step-gate,code-reviewer,db-migration,aodp-contracts}/SKILL.md`
- [x] `ARCHITECTURE.md`, `PROGRESS.md`
- [x] `pyproject.toml` (`pytest`, `ruff check/format`, `mypy --strict`), `requirements.txt`, `requirements-dev.txt`, `.env.example`, `.gitignore`, `.dockerignore`
- [x] Скелет пакетов `app/*`, `tests/conftest.py`, `tests/unit/test_architecture_layers.py`, `tests/unit/test_config_and_exceptions.py`
- [x] Git-репозиторий (`main` + `dev` на `https://github.com/DaniiilPA/AODP_NEWGEN.git`).

---

### Этап 0 — Окружение и разведка реальных пакетов AODP — Готово ✅
- [x] `.venv`, зависимости, базовый Quality Gate (`26 passed`, 100% покрытие `app/`).
- [x] `scripts/probe_aodp.py` и реальные фикстуры в `tests/fixtures/` (Europe NATS + `albiondata-client.exe -i`).
- [x] Проверено масштабирование цен (`NATS = ÷ 1`, `HTTP -i = ÷ 10000`) и зафиксировано в `aodp-contracts/SKILL.md`.
- [x] `code-reviewer` (`VERDICT: APPROVE`).

---

### Этап 1 — Docker Compose, PostgreSQL, Alembic и справочники (`ao-bin-dumps`) — Готово ✅
- [x] `Dockerfile`, `docker-compose.yml` (`postgres:16-alpine` на `127.0.0.1:5433`, `nats:2-alpine`, `api`, `ingestor`, `watcher`, профиль `prod` с `caddy`).
- [x] `alembic.ini`, `alembic/env.py`, ORM-модели, миграция `45c677a7e843_initial_schema.py` (обратимость проверена на `albion_db_test`).
- [x] `catalog_parser.py`, `dumps_fetcher.py`, `catalog_repo.py`, `catalog_service.py`, `scripts/sync_catalog.py`.
- [x] Тесты: `test_catalog_parsing.py`, `test_db_smoke.py`, `test_stage1_regressions.py` (`41 passed`, 86% покрытие) + `code-reviewer` (`VERDICT: APPROVE`).

---

### Этап 2 — Ядро сбора данных (`market-ingestor` + приватный HTTP `-i` + локальный NATS) — Готово ✅
- [x] `app/schemas/{aodp,events}.py`, `app/core/normalization.py` (на всех 4 реальных фикстурах Этапа 0).
- [x] `app/infra/{nats_bus,aodp_nats_client}.py`, `app/repositories/market_repo.py` (батч-`UPSERT` + `timescale` миграция `a7e2b91c4d30` + TTL-чистка `market_orders`).
- [x] `app/services/ingest_service.py`, `app/main.py`, `app/api/{dependencies,health,ingest}.py`, `app/workers/nats_ingestor.py`.
- [x] Тесты: `test_normalization.py`, `test_nats_ingestor_and_client.py`, `test_ingest_api.py`, `test_stage2_regressions.py` (`69 passed`, 88% покрытие) + `code-reviewer` (`VERDICT: APPROVE`).

---

### Этап 3 — Read API и OpenAPI контракты — Готово ✅
- [x] `app/schemas/market.py`, `app/services/market_service.py`, `app/api/market.py` (`orderbook`, `history`, `stats`).
- [x] Тесты: `test_market_api.py`, `test_openapi_contracts.py`, `test_stage3_regressions.py` (`73 passed`, 88% покрытие) + `code-reviewer` (`VERDICT: APPROVE`).

---

### Этап 4 — Движок отслеживания перебитий (`order-watcher`) — Готово ✅
- [x] `app/core/outbid_rules.py` (100% покрытие), `app/schemas/tracking.py`, `app/repositories/tracking_repo.py`.
- [x] `app/services/order_watcher_service.py` (commit-safe `PendingCacheUpdate`, in-memory кэш, обновление по `albion.tracked.changed`).
- [x] `app/api/tracked_orders.py`, `app/workers/order_watcher.py`.
- [x] Тесты: `test_outbid_rules.py`, `test_order_watcher_worker.py`, `test_tracked_orders_api.py`, `test_stage4_regressions.py` (`102 passed`, 87% покрытие) + `code-reviewer` (`VERDICT: APPROVE`).

---

### Этап 4.5 — Командный бэкенд, повторные перебития (`×N`), игнор и чистка диска — Готово ✅
- [x] **Конфиг (`app/core/config.py`, `.env.example`):** `INGEST_SECRETS` (валидация длины, меток `<= 64`, дубликатов секретов, fallback на `INGEST_SECRET`), `TELEGRAM_ALLOWED_CHAT_IDS`, `HISTORY_TTL_DAYS_INTRADAY=14`, `HISTORY_TTL_DAYS_DAILY=60`, `GOLD_TTL_DAYS=90`, `DONE_ORDER_TTL_DAYS=30`, `ENV=dev|prod` (отключение Swagger/OpenAPI в `prod`).
- [x] **Миграция Alembic (`cd8b2df43a22_stage45_team_repeat_outbids_and_ignore.py`, обратимость проверена на `albion_db_test`):**
  - В `tracked_orders`: `character_name VARCHAR(64) NULL`, `outbid_count INTEGER NOT NULL DEFAULT 0`, `CHECK` статуса расширен на `'ignored'`, индекс `ix_tracked_orders_sync_scope`.
  - В `market_histories`: индекс `ix_market_histories_ttl` на `(timescale, bucket_timestamp)`.
  - Новые таблицы: `tracked_order_competitors`, `tracked_order_alerts`, `ignored_items`, `client_heartbeats`, `tg_chat_settings`.
- [x] **Точный учёт перебитий и сводка конкурентов:** исключение общих командных `my_order_id`, race-safe `mark_outbid_notified` (обновляет `tracked_orders` до вставки в `tracked_order_competitors`), топ-5 конкурентов и сумма штук из `market_orders`, событие `albion.tracked.resolved`.
- [x] **Авто-синк `myorders.ingest` и игнор:** строгий скоуп закрытия `(character_name, location_id, auction_type)` включая пустой снапшот `Orders: []` (и защита от неполного скоупа), `CharacterName max_length=64`, сохранение `origin='manual'`, `'paused'`, `'ignored'` и `ignored_items` (с батч-очисткой `tracked_order_competitors`), мульти-токен `INGEST_SECRETS` + `client_heartbeats`.
- [x] **TTL-чистка диска в `market_repo.py` / `tracking_repo.py` / `nats_ingestor.py`:** суточная чистка `market_histories` (14д / 60д), `gold_prices` (90д) и `tracked_orders` со `status='done'` (30д) с сохранением `ignored`.
- [x] **Тесты:** `test_outbid_rules.py`, `test_config_and_exceptions.py`, `test_stage45_regressions.py` (`110 passed`, **86%** покрытие `app/`, `outbid_rules.py` **100%**) + `Stage 4.5 Code Reviewer` (`VERDICT: APPROVE`).

---

### Этап 5 — Telegram-бот (`tg-notifier`) и деплой на VPS — Готово ✅
- [x] **Чистое форматирование (`app/core/tg_formatting.py`):** карточки перебития (город, `BUY`/`SELL`, предмет RU/EN, персонаж `character_name`, качество, твоя цена, `Перебито уже N раз`, список конкурентов топ-5 + «и ещё K» и сумма штук, источник), экранирование HTML, защита от лимита 4096 символов (`97%` покрытие, `mypy --strict`).
- [x] **Бот (`app/workers/tg/` + точка входа `app/workers/tg_notifier.py`, `aiogram 3.x`):**
  - Расширен AST-тест `test_architecture_layers.py` (`aiogram` только в `app/workers/tg/` и `app/workers/tg_notifier.py`).
  - `AllowedChatsMiddleware` (строгий пропуск только `TELEGRAM_ALLOWED_CHAT_IDS`, `100%` покрытие).
  - `ThrottledTelegramSender` (очередь отправки с троттлингом, `RetryAfter`, `message is not modified`, re-send удалённого сообщения, фоллбэк `edit -> ✅ Закрыто` при отказе `delete_message` >48ч).
  - Per-order `asyncio.Lock` и проверка статуса в `TgNotifierService` против гонок `outbid`/`resolved`.
  - На `albion.alert.outbid`: 1-е перебитие -> `send_message` во все не-паузовые чаты + запись `tracked_order_alerts`; повторные -> `edit_message_text` во всех чатах.
  - На `albion.tracked.resolved`: синхронное удаление карточки во всех чатах (с фоллбэком >48ч).
  - **Inline-кнопки под карточкой (БЕЗ мьюта):** `[✅ Переставил +1 (...)]`, `[✏️ Своя цена]`, `[❌ Не отслеживать]`, `[🗑 Завершить]`.
  - **Команды:** `/orders` (`[🔴 Перебитые (N)]` по городам + 5 королевских городов, пагинация, игнор ордера / игнор предмета / вернуть / завершить), `/status` (NATS/БД, 5/60 мин, `client_heartbeats`, счётчики), `/book <предмет>`, `/watch <предмет>` (FSM по индексу кандидатов), `/pause` / `/resume` (личный тихий режим).
  - FSM `waiting_price` защищён `~F.text.startswith("/")`, `/cancel` и проверкой `<= 2^63-1`; inline-правки обёрнуты в `_safe_edit`.
- [x] **Prod-деплой и безопасность VPS:**
  - `Caddyfile` (наружу только `/health` и `/*/*.ingest`; `/api/v1/*` и `/docs` -> `404`).
  - Отключение Swagger/OpenAPI в FastAPI при `ENV=prod` (покрыто `test_openapi_contracts.py`).
  - Ротация логов Docker (`max-size: "10m"`, `max-file: "3"`) во всех сервисах `docker-compose.yml` + добавлен сервис `notifier` + монтирование `Caddyfile`.
  - `README.md` с пошаговой инструкцией деплоя на VPS, настройки 2 клиентов `-i` и команд бота.
- [x] **Тесты:** `test_tg_formatting.py`, `test_tg_sender_and_middleware.py`, `test_openapi_contracts.py`, `test_stage5_regressions.py` (`120 passed`, **78%** общее покрытие `app/`) + `Stage 5 Code Reviewer` (`VERDICT: APPROVE`).

---

### Этап 6 — Мини-форк `albiondata-client` (отдельный репо)
- [ ] Небольшой форк `ao-data/albiondata-client` (~50 строк Go) для перехвата `opAuctionGetMyOpenRequests`, `opAuctionGetMyOpenOffers`, `opAuctionGetMyOpenAuctions`.
- [ ] Отправка снапшотов с `CharacterName`, `LocationId`, `AuctionType`, `IsFullSnapshot=True` и `Orders` в `POST /<token>/myorders.ingest`.
- [ ] Живая проверка на обоих ПК (обход 5 городов и нескольких общих/разных аккаунтов).
