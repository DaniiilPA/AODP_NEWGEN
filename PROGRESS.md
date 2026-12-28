# PROGRESS — Albion Market Platform

## Как продолжить разработку в новом чате

Скопируй и отправь в новом чате разработки:

> Прочитай `GEMINI.md`, `ARCHITECTURE.md` и `PROGRESS.md`. Строго соблюдай правила из `GEMINI.md` и скилл `.agents/skills/dev-step-gate/SKILL.md`. **Этапы 0–5.8**, **Этап 6** (`DaniiilPA/albiondata-client`, `master`, `333fd2c`), и весь **Этап 7 (7.1–7.8)** (Alembic HEAD `4825075ed0be`, `221` тестов / `81%` cov: Math Engine + 1 GB VPS `896m` + Auth TOCTOU/`FOR SHARE`/`token_version` + Web UI UX + кросс-вкладочный refresh + Telegram `/food` & `/ench` + Day-0 `README.md`) завершены на ветке `dev`. Впереди — живая проверка на 2 окнах браузера + `albiondata-client.exe` + Telegram и финальный мёрдж `dev → main`.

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
| 2026-12-22 | **Харденинг перед VPS (Этапы 5.1–5.3):** закрытие доменных, кодовых и SRE-дыр 3-стороннего аудита до деплоя и Этапа 6 | Исключает ложные алерты от мёртвых/просроченных ордеров, гонки кэша/тиммейтов, тихое падение в `NullEventBus`, исчерпание пула Postgres (120>100) и переполнение диска |
| 2026-12-22 | **Финальная точка харденинга (Этап 5.4):** закрытие 5 логических дыр игрового пайплайна + 4 UX-ловушек одним проходом без дальнейшего перфекционизма | Гарантирует бесперебойный цикл «5 городов → перебитие → перестановка → игнор/возврат → рестарт»; дальше — сразу деплой и Этап 6 |
| 2026-12-24 | **Этапы 5.5–5.6 (Pre-Deploy & Real-Play Fixes):** закрытие реальных блокеров 1-го дня на 1 GB RAM / 10–15 GB SSD VPS, призраков/слепоты рынка и поиска/кнопок зачарованных предметов в Telegram | Исключает падение первого деплоя (`TELEGRAM_ALLOWED_CHAT_ID=""`, OOM `notifier`/`sync_catalog`), ложные 30-мин перебития и нечитаемые кнопки `.0`–`.4` перед боевым деплоем |
| 2026-12-24 | **Этап 5.7 (Back-to-Top-1):** авто-снятие статуса `outbid` и удаление карточек в Telegram при доверенном `my_client` скане стакана, подтверждающем 0 живых конкурентов выше/ниже `my_price` | Если конкурент выкупился/отменился до перестановки, достаточно открыть стакан предмета в игре — алерт закроется сам без лишних кликов в Telegram |
| 2026-12-26 | **Этап 5.8 (Dismiss Alert):** кнопка `[👌 Скрыть до нового перебития]` (`alert_dismissed=true`) удаляет карточку в обоих чатах и запоминает текущих конкурентов (до 50), но при появлении любого *нового* конкурента лучше `my_price` снова шлёт алерт | Позволяет убрать карточку от демпера, оставаясь на тихом `🟠 outbid` в `/orders` без потери уведомлений о новых конкурентах |
| 2026-12-28 | **Этап 7 — Приоритеты и архитектура (4 этапа + аудит):** Primary наравне — **Плащи BM + Живая ходка** (14 типов, `Q1+Q2` / `Q3+Q4`, свежесть `15м/45м`, дрейф BM) и **Еда/Соусы** (`Chopped Fish` vs рыбы по buy-ордерам, `±20`, RRR на соусы+продукты, без RRR на авал. энергию); Secondary — **Зачарование** (`96/192/288/384`); Web UI на `Jinja2 + CSS + JS` поверх чистого JSON API `/api/v1/math/*` | 0 новых контейнеров и Node.js на 1 GB VPS, строгая изоляция фронта от бэкенда, компактные диффы для ревью на каждом этапе |
| 2026-12-28 | **Этап 7 — Каскад цен и комиссии:** закуп компонентов по `best_buy` + явные переключатели/ввод комиссий (`Премиум`, `+2.5%` buy-order, `4%/8%` BM, `6.5%/10.5%` sell); каскад `override → Postgres <=24ч → AODP 5 королевских (в aodp_price_snapshots) → скан клиентом / ручной ввод / пропуск`; отсечка мусорных buy-ордеров (`<25% sell_min`), средняя (`<=1.35x`) или лучшая объективная цена (`>1.35x`) | Полное соответствие реальному закупу через buy-ордера, защита от редких/мусорных цен и изоляция `market_orders` от REST fallback |
| 2026-12-28 | **Этап 7 — Auth и Telegram:** полноценная Auth (`users` + `scrypt`, `refresh_tokens` SHA-256 с ротацией и family revocation, Access JWT 15м + Refresh 14д в `HttpOnly` cookies, CSRF, rate-limit `/login`, CLI `manage_users.py`); в Telegram — **ТОЛЬКО** `/food` и `/ench` (плащи BM и ходка живут строго в Web UI) | Production-безопасность без OAuth и Redis (~2 MB RAM), персональное авторство действий (`daniil`/`friend`), чистый чат перебитий в Telegram |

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

### Этап 5.1 — Доменная надёжность: свежесть ордеров, гонки кэша и авто-синк — Готово ✅
- [x] **Свежесть конкурентов и защита от мёртвых/просроченных ордеров:**
  - `COMPETITOR_FRESHNESS_MINUTES` (дефолт `30`) в `app/core/config.py` и фильтр `MarketOrder.updated_at >= now - freshness` в `MarketRepository.get_competing_orders()` (+ передача `updated_at` в `CompetingOrderSummary`), чтобы мёртвые ордера из 48ч TTL не отравляли топ и цену `[✅ Переставил +1]`.
  - Отбрасывание истёкших ордеров (`expires_at <= now`) на входе в `IngestService.ingest_orders` (+ `expires_at` в `OrderUpsertedEvent`).
  - Защита свежих строк `source='my_client'` от перезаписи старым `aodp_nats` (окно приоритета, например `MY_CLIENT_PRIORITY_MINUTES=10`) в `market_repo.upsert_orders` с `RETURNING order_id`, чтобы не публиковать отброшенные дубли; в `upsert_histories` — защита от отката `item_count` открытого бакета (`IS DISTINCT FROM` / приоритет большего `item_count`).
  - В `app/core/outbid_rules.py`: повторное перебитие по уже виденному `competitor_order_id` триггерится только при **усилении** цены (`new > old` для `request`, `new < old` для `offer`), исключая осцилляцию `outbid_count`.
- [x] **Optimistic lock кэша `order-watcher` и консистентность `last_notified_price`:**
  - Передача `expected_my_price` в `TrackingRepository.mark_outbid_notified()` с условием `WHERE my_price = :expected_my_price` (защита от порчи свежепереставленного ордера устаревшим кэшем).
  - Обновление `last_notified_price` в `mark_outbid_notified` на лучшую цену конкурента (`GREATEST` / `LEAST`), а не цену последнего по `order_id` события.
  - Флаг `cache_dirty = True` в `OrderWatcherService.handle_order_upserted`, чтобы удалённые/игнорированные ордера гарантированно вычищались из `_cache` при `new_outbid_count is None`.
  - При `PATCH` ордера из `outbid` в `paused`/`active` без смены цены выставлять `resolved=True` и публиковать `albion.tracked.resolved`.
- [x] **Командный авто-синк `myorders.ingest` и защита от self-outbid:**
  - При закрытии своего ордера в `sync_my_orders` удалять его `my_order_id` из `market_orders` и включать недавние `done` (`ORDER_TTL_HOURS`) в `list_all_own_order_ids()` (исключение ложных перебитий от своих отменённых ордеров).
  - Запрет full-snapshot закрытия при `skipped > 0` и валидация `order.location_id == scope_location_id`; при чистом full-snapshot (`skipped == 0`) закрывать исчезнувшие `auto_sync` ордера в статусах `ignored`/`paused` -> `done` (защита от «зомби»).
  - Убирать `my_order_id` из `tracked_order_competitors` при появлении новых командных ордеров + защита от дубля `manual` `/watch` + `auto_sync` (привязка совпадающего ручного ордера без `my_order_id` с учётом `character_name`) + проверка `get_by_my_order_id(competitor.order_id)` перед созданием алерта.
  - Чанкование bulk `INSERT` (`to_insert`) и `IN (...)` в `sync_my_orders` (защита от лимита 32 767 параметров PostgreSQL).
  - Явная валидация/ответ при `IsFullSnapshot=True` с неполным скоупом (`CharacterName`/`LocationId`) и синхронизация `.agents/skills/aodp-contracts/SKILL.md` (`CharacterName`, `LocationId`, `VARCHAR(64)`).
- [x] **Валидация типов, границ и Read API:**
  - Фильтр `0 <= AlbionId <= 2_147_483_647` в `IngestService.ingest_histories`, `le=INT64_MAX`/`INT32_MAX` в `app/schemas/tracking.py`, `OverflowError` в `parse_timestamp_utc` / `MarketService` / `TrackedOrderService`.
  - Маппинг `IntegrityError` на `ConflictError` (HTTP `409`) при гонке уникальности `my_order_id` в `TrackedOrderService`.
  - Нормализация `location_id` через `normalize_location_id` и корректный расчёт `spread` (не смешивать несовместимые качества) в `MarketService`; экранирование `\`, `%`, `_` в `CatalogRepository.search_items`.
- [x] **Тесты и приёмка:** unit + integration регрессии `tests/integration/test_stage51_regressions.py`, полный Quality Gate и `code-reviewer` (`VERDICT: APPROVE`), коммит и пуш в `origin/dev`.

---

### Этап 5.2 — Надёжность Telegram-бота, UX команды и защита от штормов — Готово ✅
- [x] **Гонки, локи, дебаунс и жизненный цикл `TgNotifierService` (`app/workers/tg_notifier.py`):**
  - Строгая проверка `order_row.status == "outbid" and order_row.my_price == event.my_price` (защита от ghost-карточек при переупорядочивании NATS).
  - Refcounted `@asynccontextmanager` для `_order_locks` (без гонки pop-while-held и утечки памяти).
  - Обработка `IntegrityError` вокруг `upsert_alert` (удаление отправленного сообщения при удалении ордера) и поштучное удаление из `tracked_order_alerts` по `(tracked_order_id, chat_id)` только при успешном `delete_or_close`.
  - Для чата на `/pause` с **уже существующей** карточкой выполнять тихий `edit_html` (в Telegram редактирование не шлёт пуш), чтобы карточка и кнопка `+1` не устаревали.
  - Дебаунс/коалесинг пачки событий `albion.alert.outbid` по `tracked_order_id` (~350 мс) с безопасным отделением in-flight задач в `_inflight_tasks` и `drain_pending()`.
  - Корректный старт/shutdown: `connect`/`subscribe` внутри `try...finally`, на `SIGTERM` сначала `dp.stop_polling()` затем ожидание/отмена `polling_task`, фатальную ошибку `polling_task` пробрасывать наверх (ненулевой exit code).
- [x] **Надёжность `ThrottledTelegramSender` и безопасное HTML-форматирование:**
  - В `app/workers/tg/sender.py`: освобождать `_pace_lock` сразу после `_pace()` (per-chat абсолютные дедлайны + `_push_retry_after` на `429`), короткий exponential backoff ретрай на `TelegramNetworkError` / `TelegramServerError` / `TimeoutError`.
  - В `app/core/tg_formatting.py`: исправить `clamp_message()` (обрезка по `\n`, `_trim_incomplete_markup`, закрытие незакрытых HTML-тегов `<b>`/`<i>`/`<code>` без `400 Bad Request`), добавить вывод `[Q4]` при `comp.quality != quality` и возраста конкурента (>=2 мин), кламп `suggested_reprice <= INT64_MAX`.
- [x] **Хэндлеры, middleware и командный UX (`app/workers/tg/`):**
  - `AllowedChatsMiddleware`: поддержка `InaccessibleMessage` (`event.message is not None` -> `event.message.chat.id`), чтобы кнопки на карточках >48ч не зависали.
  - Защита от конкурентных кликов тиммейтов (`alerts.py`, `FOR UPDATE` на `r1`/`ig`/`dn`): обновлять цену только если ордер в `outbid` и новая цена улучшает `my_price` (не воскрешать `done`, не откатывать цену тиммейта, не мутировать `ignored`); после репрайса / `/watch` проверять свежих конкурентов в `market_orders` и предупреждать если цена уже перебита; в промпте `[✏️ Своя цена]` выводить предмет/город/текущую цену и предупреждать при вводе той же цены.
  - Каскадный игнор предмета (`igi` и `POST /api/v1/tracked-orders/ignored-items`): переводить все подходящие `active`/`outbid` ордера в `ignored` + публиковать `changed`/`resolved`; добавить команду **`/ignored`** в Telegram (список чёрного списка с кнопками `[❌ Убрать]`).
  - Доработки `/orders`, `/watch`, `/book`, `/status`:
    - `/orders`: отображать нестандартные локации (порталы/ресты/острова, безопасный `pack()`), добавить кнопку `[✏️ Изменить цену]` в карточке ордера, `list_active_location_ids()` на уровне SQL, название локации из справочника в `on_list`.
    - `/watch`: проверка `0 <= idx < len(candidates)`, валидация `auction_type`/`location_id`, обработка `PydanticValidationError`, выбор качества (Q1–Q5).
    - `/book`: добавить `Caerleon / Brecilien / Black Market` и выбор предмета при нескольких совпадениях (с фоллбэком на все качества, если Q1 пуст).
    - `/status`: вывести `count_recent_orders_by_source` (5/60 мин отдельно `AODP NATS` vs `my_client`) и статус подключения локального NATS.
- [x] **Тесты и приёмка:** unit-тесты (`clamp_message` с незакрытыми тегами, `InaccessibleMessage`, `sender` retry/lock) + `dp.feed_update` integration-тесты (`/orders`, `/watch`, `/ignored`, `/status`, `/book`, `/pause`/`/resume`, `rc` FSM, конкурентные клики, `drain_pending`) в `tests/integration/test_stage52_regressions.py`, полный Quality Gate и `code-reviewer` (`VERDICT: APPROVE`), коммит и пуш в `origin/dev`.

---

### Этап 5.3 — Production Hardening под VPS (2GB RAM / 20GB SSD), NATS/БД и Quality Gate — Готово ✅
- [x] **Старт, NATS-устойчивость и healthchecks:**
  - Healthcheck на `nats` в `docker-compose.yml` (`:8222/healthz` через `wget`) + `condition: service_healthy` для зависимых сервисов.
  - Retry с exponential backoff в `NatsEventBus.connect()` и `AodpNatsClient.connect_and_subscribe()`; в `app/main.py` при `ENV=prod` fail-fast вместо тихой деградации в `NullEventBus()`; проверка NATS в `/health/ready` (`503` в `prod` если NATS не подключён).
  - `error_cb` / `disconnected_cb` / `reconnected_cb` / `closed_cb` в `NatsEventBus` и `AodpNatsClient`; периодический `reload_cache()` (раз в 60с + при реконнекте NATS) в `OrderWatcherWorker`; защита от `RecursionError` в `aodp_nats_client.py`.
  - В `NatsIngestorWorker`: батчинг `handle_history`, конфигурируемая/отключённая по умолчанию публикация `albion.history.upserted` (`PUBLISH_HISTORY_EVENTS=false`), ограниченный re-queue при временной ошибке БД в `_persist_order_batch`, проверка `stop_event.is_set()` в `_periodic_flush_loop`, `try/except` на финальный flush перед `event_bus.close()`.
  - Docker `HEALTHCHECK` для `api` (`/health/ready`) и воркеров (`ingestor`, `watcher`, `notifier` через heartbeat-файл `/tmp/healthy` и `app/workers/_health.py`).
- [x] **PostgreSQL, пулы, диск и производительность на 2GB VPS:**
  - Настраиваемые `DB_POOL_SIZE`, `DB_MAX_OVERFLOW`, `pool_recycle=1800`, `statement_timeout` в `app/core/config.py` и `app/db/session.py` (в `docker-compose.yml`: суммарно `<= 20` соединений вместо 120).
  - Тюнинг PostgreSQL в `docker-compose.yml` (`shared_buffers=256MB`, `effective_cache_size=768MB`, `work_mem=8MB`, `maintenance_work_mem=64MB`, `max_connections=50`), `mem_limit` для всех сервисов, общий `image: albion-market:latest`, единая подстановка `POSTGRES_PASSWORD` в `DATABASE_URL` (`DATABASE_URL` закомментирован в `.env.example`).
  - Одноразовый init-сервис `migrate` (`alembic upgrade head`, `restart: "no"`) с `condition: service_completed_successfully` в `docker-compose.yml` + обновление `README.md`.
  - Быстрый `get_stats()` и `get_fast_status_stats()` (`/status`) без `COUNT(*)` по `market_histories` и без seq-scan по `market_orders` (`pg_class.reltuples` + индексный `MAX(updated_at)`).
  - Батчевые и индексные TTL-удаления: `cleanup_stale_orders` чанками по `ORDER BY order_id LIMIT 5000`; `cleanup_stale_histories` разбит по `timescale IN (0, 2)`, `timescale = 1`, `timescale > 2` (через `ctid` + `ix_market_histories_ttl`); первый запуск daily cleanup через 60с после старта + далее каждые 6ч (вместо ожидания 24ч).
  - Миграция Alembic `1e765739a654` (обратимость `upgrade -> downgrade -1 -> upgrade` проверена на `albion_db_test`): перестановка индекса `ix_market_orders_book` на `(item_id, location_id, auction_type, unit_price, quality)` + `fillfactor=80` и более частый `autovacuum` для `market_orders`.
- [x] **Безопасность периметра, контейнеры и синхронизация доков:**
  - `Caddyfile`: log-фильтр редакции `request>uri` / `request>orig_uri` (чтобы `INGEST_SECRET` не утекал при `502`/`504`) + `request_body { max_size 5MiB }`.
  - `app/core/config.py`: `INGEST_SECRET` необязателен если задан `INGEST_SECRETS`; запрет плейсхолдеров (`change-me-...`, `postgrespassword`) при `ENV=prod`; кэширование `resolved_ingest_secrets()` с инвалидацией по ключу; в `app/api/ingest.py` ловим `RecursionError` в `_read_bounded_json`.
  - `Dockerfile` (права `/app` read-only для `appuser`), `.dockerignore` (`*.log`), пин версий в `requirements.txt`, исправлен docstring в `scripts/sync_catalog.py`.
  - Синхронизированы `ARCHITECTURE.md` (`client_heartbeats`, `tg_chat_settings`), `app/core/math_engine/__init__.py` и `README.md` (`POSTGRES_PASSWORD`, `migrate`, `/ignored`).
- [x] **Расширение Quality Gate и приёмка:**
  - `mypy app` — **0 ошибок во всех 55 файлах `app/`**; обновлены команды в `GEMINI.md` и `.agents/skills/dev-step-gate/SKILL.md`.
  - Реальный NATS smoke-тест (`tests/integration/test_nats_smoke.py`) + регрессии `tests/integration/test_stage53_regressions.py` (`133 passed`, **80%** покрытие `app/`), обратимость Alembic + `Stage 5.3 Code Reviewer` (`VERDICT: APPROVE`), коммит и пуш в `origin/dev`.

---

### Этап 5.4 — Финальный фикс логики игрового пайплайна — Готово ✅
- [x] **Усыновление `/watch` без зомби (`app/repositories/tracking_repo.py`):** при привязке `my_order_id` к ручному ордеру в `sync_my_orders` переводить `adopted.origin = "auto_sync"`, чтобы перестановка/закрытие в игре закрывали его full-snapshot'ом без двойных алертов.
- [x] **Перепроверка свежих конкурентов после репрайса / `/watch` / `unig` (`order_watcher_service.py`, `order_watcher.py`):** добавлен `recheck_active_orders_against_market()` (при `reload_cache` / `albion.tracked.changed` / старте / реконнекте / каждые 60с по окну `COMPETITOR_FRESHNESS_MINUTES`), чтобы уже перебитый ордер сразу получал живую карточку в обоих чатах, с синхронизацией `last_notified_price` с `best_competitor_price` из `get_competing_orders()` и bounded-проверкой некэшированных своих ордеров.
- [x] **Удаление карточек при `DELETE` и самовосстановление `tg_notifier`:**
  - В `TrackingRepository.delete_order` добавлена блокировка `FOR UPDATE` родительской строки до чтения `(chat_id, message_id)` и каскадного `DELETE` + передача `alert_targets` в `TrackedResolvedEvent` (плюс закрытие всех отправленных в цикле чатов при `IntegrityError` в `handle_outbid_event_bytes` и защита от out-of-order `resolved` по `last_notified_at > resolved_at` и timestamp в `_pending_events`).
  - В `TgNotifierService` добавлен `reconcile_alerts()` (при старте, на `on_reconnect` и раз в 60с): закрытие висячих записей `tracked_order_alerts` для `status != 'outbid'` и досылка пропущенных карточек для `status == 'outbid'` (с корректным `order_sent` при `IntegrityError`).
- [x] **Синхронизация `/ignored` ↔ `status='ignored'` (`tracking_repo.py`, `order_watcher_service.py`, `orders.py`):** при удалении предмета из `/ignored` непокрытые `ignored`-ордера возвращаются в `active` (+ `notify_changed`); в `unig` предупреждение с `show_alert=True`, если предмет всё ещё в `/ignored` (и отказ для `done`/`active`/`outbid`); в `ignore_orders_for_item` также переводятся `paused` → `ignored`; порядок публикации `notify_resolved` до `notify_changed` во всех роутерах и хэндлерах.
- [x] **Чистые FSM и мелкий UX бота (`app/workers/tg/fsm.py`, `alerts.py`, `orders.py`, `market.py`, `keyboards.py`, `tg_formatting.py`):**
  - Выделен `clear_input_state()` без `state.clear()` поверх `book_candidates`/`ignored_candidates` (сброс активного ввода на `/orders`, `/book`, `/ignored`, `/status`, `r1`, `/cancel`); `book_candidates_by_msg` по `message_id` (макс. 10, устаревшие пикеры безопасно возвращают «Список устарел»).
  - Безопасная обработка `InaccessibleMessage` (>48ч) в `rc` / `on_watch_qual` / `_safe_edit` / `on_book_select`.
  - В `/book`: вывод реального возраста (`updated_at`) лучшего ордера и per-city fallback на все качества с пометкой `[все кач.]`, если Q1 пуст.
  - В `/orders`: сортировка `outbid → active → paused → ignored`, `format_order_button_label` с иконкой статуса и видимой ценой (≤40 символов), `FOR UPDATE` + запрет воскрешения `done` в `ig`/`unig`/`rc`, скрытие лишних кнопок для `done`/`ignored` в детальной карточке.
- [x] **Тесты и приёмка:** добавлен `tests/integration/test_stage54_regressions.py` + юнит-тесты в `test_tg_formatting.py`, обновлены `test_stage51_regressions.py` и `test_order_watcher_worker.py`; прогнаны `ruff check`, `ruff format --check`, `mypy app` (56 файлов, 0 ошибок), `pytest --cov=app` (`140 passed`, **79%** покрытие), `Stage 5.4 Code Reviewer` (`VERDICT: APPROVE`), коммит и пуш в `origin/dev`.

---

### Этап 5.5 — Выживаемость на 1 GB VPS, SSD 10–15 GB и живой ингест (`-i`) — Готово ✅
- [x] **Старт на 1 GB RAM без падений (`config.py`, `.env.example`, `docker-compose.yml`, `dumps_fetcher.py`, `catalog_service.py`, `README.md`):**
  - В `app/core/config.py`: принимать пустую строку `TELEGRAM_ALLOWED_CHAT_ID=""` как `None` (`@field_validator(mode="before")`).
  - В `.env.example`: закомментировать `# TELEGRAM_ALLOWED_CHAT_ID=` и оставить `AODP_NATS_URL=` пустым (чтобы не перебивал `ALBION_SERVER=west|east`).
  - Перебалансированы `mem_limit` под реальные RSS (`notifier: 256m` под `aiogram 3.34`, `watcher: 128m`, `migrate: 256m`, `postgres: 256m` с `shared_buffers=96MB`, `maintenance_work_mem=24MB`, `autovacuum_work_mem=16MB`, `autovacuum_max_workers=2`, `max_parallel_workers_per_gather=0`).
  - Заменён `python -c` в `x-worker-healthcheck` на shell-проверку `test -n "$(find /tmp/healthy -mmin -2 2>/dev/null)"` (<2 MB RAM), увеличен `api` healthcheck `interval: 30s`; ограничены буферы `nats-py` (`pending_msgs_limit=4096`, `pending_bytes_limit=8 * 1024 * 1024`) в `aodp_nats_client.py` и `nats_bus.py`.
  - Снижен пик RAM `sync_catalog`: `json.loads(response.content)` в `dumps_fetcher.py`, `del raw_items`/`del raw_world` до `upsert_items` в `catalog_service.py`, в `README.md` запуск через `docker compose run --rm --no-deps migrate python -m scripts.sync_catalog`; также поправлены `https+pow://`, предупреждение про отсутствие `/` в конце URL и буквенно-цифровой `POSTGRES_PASSWORD`.
- [x] **SSD 10–15 GB и безопасная TTL-чистка (`ingest_service.py`, `market_repo.py`, `nats_ingestor.py`, Alembic):**
  - В `IngestService.ingest_histories`: отбрасываются бакеты старше `HISTORY_TTL_DAYS_INTRADAY` (`timescale IN (0, 2)`) / `HISTORY_TTL_DAYS_DAILY` (`timescale = 1` / `> 2`) до `UPSERT`.
  - В `cleanup_stale_orders` / `cleanup_stale_histories`: `ctid`-удаления с `single_batch=True` и `commit()` после каждого батча по 5000 в `NatsIngestorWorker`.
  - Обратимая миграция Alembic `b7e2f4c1a9d0`: `autovacuum_vacuum_scale_factor=0.05`, `autovacuum_analyze_scale_factor=0.02` для `market_histories` (обратимость `upgrade -> downgrade -1 -> upgrade` проверена на `albion_db_test`).
- [x] **Совместимость с живым `albiondata-client -i` (`app/schemas/aodp.py`, `app/core/normalization.py`):**
  - Ослаблены входные схемы (`RawMarketOrderPayload.QualityLevel: int`, `AuctionType: str`; `RawMarketHistoryPayload.QualityLevel: ge=0, le=5` с пропуском `0` как `skipped`; `RawGoldPricePayload.Prices/Timestamps: list[...] | None = None`), чтобы битая строка, фильтр «Все качества» (`0`) или пустое золото возвращали `200` со `skipped` и записывали heartbeat вместо `422`.
- [x] **Тесты и приёмка:** добавлен `tests/integration/test_stage55_regressions.py` + юнит-тесты (`config`, `nats-py` limits), `freezegun` в `test_ingest_api.py` и `now=` в `test_stage2_regressions.py`, `docker compose --profile prod config --quiet`, обратимость Alembic на `albion_db_test`, `ruff check`, `ruff format --check`, `mypy app` (56 файлов, 0 ошибок), `pytest --cov=app` (`144 passed`, **80%** покрытие), `Stage 5.5 Code Reviewer` (`VERDICT: APPROVE`), коммит и пуш в `origin/dev`.

---

### Этап 5.6 — Живой рынок без призраков и командный Telegram UX — Готово ✅
- [x] **Живой рынок без призраков, слепоты и ложных `×N` (`ingest_service.py`, `market_repo.py`, `tracking_repo.py`, `order_watcher_service.py`):**
  - При `IngestService.ingest_orders(..., source="my_client")` (только при `len(raw_orders) == len(normalized)` и одном `(item_id, location_id, auction_type)`) подчищать пропавшие ордера-призраки через `MarketRepository.prune_vanished_orders(...)`: строгий фильтр `MarketOrder.quality.in_(qualities)` (безопасно для exact-quality фильтра, например `Q3`), защитное окно `updated_at < now - 15s`, page-2 guard (`better_recent >= 10` свежих `my_client` ордеров за 5 мин) и нижняя/верхняя граница цены при `len(keep_order_ids) >= 50`.
  - В `MarketRepository.upsert_orders`: разрешить `aodp_nats` обновлять свежий `my_client`, если `excluded.expires_at > MarketOrder.expires_at` или (`excluded.expires_at == MarketOrder.expires_at` и `excluded.amount < MarketOrder.amount`) — без 10-минутной слепоты в живой `+1` войне.
  - В `TrackingRepository.sync_my_orders`: при удалении командных `my_order_id` из `tracked_order_competitors` возвращать `tracked_order_id` и авто-сбрасывать `outbid` → `active` + `TrackedResolvedEvent`, если чужих конкурентов не осталось; в `update_order(status="done")` также удалять `row.my_order_id` из `market_orders`.
  - В `OrderWatcherService` (`handle_order_upserted` и `recheck_active_orders_against_market`): записывать все показанные на карточке `top_rows` в `tracked_order_competitors` / `seen_competitors` (инкремент `outbid_count` остаётся `+1`), исключая ложную накрутку `Перебито уже 2, 3, 4 раз`.
- [x] **Поиск зачарованных предметов (`6.2`, `4.3`, `@2`) и читаемые кнопки (`catalog_parser.py`, `catalog_repo.py`, `tg_formatting.py`, `keyboards.py`, `orders.py`, `market.py`):**
  - Чистый парсер тира/зачара (`6.2`, `T6.2`, `@2`, `T6`) + пословный `ILIKE` в `CatalogRepository.search_items`; `limit=9` в `/book` и `/watch` с подсказкой при усечении `>8`; в `/book` фоллбэк на raw `item_id` только для ASCII-ID (`[A-Za-z0-9_@]+`).
  - Префикс тира/зачара (`T6.3 ...`) в начале кнопок `/watch`, `/book`, `/orders`, `/ignored` через `parse_item_metadata` (в `/ignored` динамический `max_len`, чтобы закрывающая `)` не обрезалась); вывод `[Q2..Q5]` в `format_orders_page`.
- [x] **Командный Telegram UX и устойчивость (`alerts.py`, `orders.py`, `market.py`, `keyboards.py`, `sender.py`, `tg_notifier.py`):**
  - `alerts.py`: сохранять `original_price` в FSM `[✏️ Своя цена]` и не откатывать новую цену тиммейта под `FOR UPDATE`; парсить цену с пробелами/запятыми (`re.sub(r"[\s_,]+", "", ...)`); фильтр `F.text.casefold() != "отмена"` на `on_reprice_custom_input` пропускает `"отмена"` в глобальный `cmd_cancel`.
  - `sender.py` + `tg_notifier.py`: обрабатывать `TelegramForbiddenError` / `chat not found` (чистить БД-строку при закрытии + 15-мин cooldown на отправку без шторма каждые 60с); в `reconcile_alerts()` фоллбэк >30 мин брать из `tracked_order_competitors` (с исключением `own_ids`) вместо фейковых `1 шт. · 1 ед.`; guard `event.outbid_count < order_row.outbid_count`; запускать реконсиляцию на `on_reconnect` через `asyncio.Event`; вызывать `bot.set_my_commands(...)` на старте; в `/resume` сообщать о количестве текущих перебитых ордеров.
  - `orders.py` + `market.py` + `keyboards.py`: единый глобальный `/cancel` + `"отмена"` + `clear_input_state` в `on_order_action` / `/pause` / `/resume` / `/help` / `/watch`; проверка протухшей сессии на каждом шаге `/watch` (и пропуск пикера при 1 точном совпадении); `⬅️ К списку` возвращает на текущую страницу города; `/ignored` по `message_id` + пагинация + кнопка `🚫 Игнорить в городе` (`igc`) рядом с `🚫 Игнорить везде` (`igi`) с числом скрытых ордеров; `/book` добирает пустую сторону (Buy или Sell) через `quality=None` и показывает возраст `min(timestamps)`.
- [x] **Тесты и приёмка:** добавлен `tests/integration/test_stage56_regressions.py` + юнит-тесты (`test_catalog_parsing.py`, `test_tg_formatting.py`, `test_tg_sender_and_middleware.py`), обновлены `test_stage45_regressions.py` и `test_stage54_regressions.py`; `docker compose --profile prod config --quiet`, `ruff check`, `ruff format --check`, `mypy app` (56 файлов, 0 ошибок), `pytest --cov=app` (`149 passed`, **79%** покрытие), `Stage 5.6 Code Reviewer` (`VERDICT: APPROVE`), коммит и пуш в `origin/dev`.

---

### Этап 5.7 — Авто-снятие алерта при исчезновении конкурента (Back-to-Top-1) — Готово ✅
- [x] **Доверенный результат скана (`app/repositories/market_repo.py`, `app/services/ingest_service.py`):**
  - Различать в `MarketRepository.prune_vanished_orders(...)` доверенный single-scope скан (`trusted=True`, даже если удалено `0` строк — например, конкурент уже был подчищен/истёк ранее) и отброшенный page-2 скан (`better_recent >= 10` в 5-мин окне → `trusted=False`) через `PruneResult(deleted: int, trusted: bool)`; задокументирован trade-off эвристики.
  - Добавлены `VerifiedMarketScope(item_id, location_id, auction_type, observed_qualities, pruned_count)` и опциональное поле `verified_scope: VerifiedMarketScope | None = None` в `IngestStats` (без поломки существующих вызовов `ingest_orders`).
- [x] **Авто-сброс `outbid → active` (`app/schemas/events.py`, `app/core/tg_formatting.py`, `app/repositories/tracking_repo.py`, `app/services/order_watcher_service.py`, `app/api/dependencies.py`, `app/api/ingest.py`):**
  - Добавлены `"competitor_gone"` в `ResolvedReason` (`app/schemas/events.py`) и понятный фоллбэк-текст `✅ Конкурент исчез — ты снова топ-1` в `format_resolved_fallback` (`app/core/tg_formatting.py`, для карточек >48ч).
  - В `TrackingRepository`: добавлены `list_outbid_for_scope_for_update(...)` (`ORDER BY id ASC FOR UPDATE SKIP LOCKED` против дедлоков и блокировок) и `reset_outbid_orders_to_active(rows, now)` (сброс `status="active"`, `outbid_count=0`, `last_notified_price=None`, `last_notified_at=None`, батч-очистка `tracked_order_competitors`).
  - В `TrackedOrderService`: опциональный `market_repo: MarketRepository | None = None` (передаётся в `app/api/dependencies.py::get_tracked_order_service`), реализован `resolve_cleared_outbids(...)` (проверка живых конкурентов через `get_competing_orders` с исключением `own_ids` и учётом `COMPETITOR_FRESHNESS_MINUTES`; задокументирован cross-quality freshness trade-off).
  - В `app/api/ingest.py::ingest_market_orders`: `resolve_cleared_outbids(...)` вынесен в **отдельную транзакцию** после `session.commit()` для `ingest_orders` (освобождает локи `market_orders` до локов `tracked_orders`, исключая AB-BA deadlock `40P01` с `myorders.ingest` / `PATCH status='done'`), с безопасным rollback при 0 сбросов или ошибке; после commit публикуются `notify_resolved(resolved_events)` и `notify_changed("competitors_cleared")` перед `publish_orders(persisted)`.
- [x] **Изоляция тестов от `.env`, регрессии и приёмка:**
  - В `tests/conftest.py` и `tests/unit/test_config_and_exceptions.py`: изоляция от локального `.env` (`INGEST_SECRETS=""`, `ENV="dev"`, `_env_file=None`).
  - Интеграционные регрессии `tests/integration/test_stage57_regressions.py` на `albion_db_test` (6 сценариев: E2E buy + удаление карточек в 2 чатах, `pruned_count == 0`, частичное исчезновение 1 из 2 конкурентов, page-2 / opposite-side / other-quality guards, симметричный sell, а также cross-quality Q2 buy/sell + пустые входы `prune_vanished_orders`).
  - Юнит-тест `format_resolved_fallback(reason="competitor_gone")` в `tests/unit/test_tg_formatting.py`.
  - Quality Gate: `ruff check`, `ruff format --check`, `mypy app` (56 файлов, 0 ошибок), `pytest tests/unit -q` (`100 passed`), `pytest --cov=app` (**`155 passed`, 79% покрытие**), `Stage 5.7 Code Reviewer` (**`VERDICT: APPROVE`**).
- [x] **Обзор всех активных ордеров в `/orders` (`tg_formatting.py`, `callbacks.py`, `keyboards.py`, `orders.py`):**
  - Вывод всех `active`/`outbid` ордеров с группировкой по городам прямо в `/orders` (превью до 20 + «…и ещё K», `[Q]`, `[персонаж]`, цена конкурента и `×N`, общий хелпер `_compact_item_name`), кнопка `[📋 Все активные (N)]` (`OrdersNavCB(view="all")`) с пагинацией и счётчики ордеров прямо на кнопках городов; юнит- и интеграционные тесты (`157 passed`, **79%** покрытие), `Orders Overview Code Reviewer` (**`VERDICT: APPROVE`**).

---

### Этап 5.8 — Кнопка «👌 Скрыть до нового перебития» (Dismiss Outbid Alert) — Готово ✅
- [x] **Схема БД и Alembic (`app/db/models/tracking.py`, `alembic/versions/c4d9e1f2a8b3_stage58_alert_dismissed.py`):**
  - Добавлен флаг `tracked_orders.alert_dismissed BOOLEAN NOT NULL DEFAULT FALSE` (`upgrade -> downgrade -1 -> upgrade` проверено на `albion_db_test`).
- [x] **Доменная логика и бот (`events.py`, `tracking.py`, `tg_formatting.py`, `tracking_repo.py`, `order_watcher_service.py`, `callbacks.py`, `keyboards.py`, `alerts.py`, `orders.py`, `tg_notifier.py`):**
  - Новая причина `"dismissed"` в `ResolvedReason` и фоллбэк-текст `👌 Скрыто до нового перебития`; в `/orders` (превью, список, кнопки, карточка ордера) скрытые `outbid` показываются тихой иконкой `🟠` (и пометкой `(алерт скрыт)`).
  - Кнопка `[👌 Скрыть до нового перебития]` (`AlertActionCB(action="ak")`) под карточкой перебития: сохраняет `status='outbid'`, ставит `alert_dismissed=true`, дозаписывает до 50 живых конкурентов из `market_orders` в `tracked_order_competitors` (`ON CONFLICT DO NOTHING` — не глушит агрессивный репрайс существующего конкурента и не ослабляет порог), удаляет карточки в обоих чатах и подавляет `reconcile_alerts()`.
  - Проверка `row.status == "outbid"` в `TrackedOrderService.dismiss_outbid_alert(...)`; сброс `alert_dismissed=false` на всех переходах (`mark_outbid_notified`, `update_order`, `reset_outbid_orders_to_active`, `sync_my_orders`, `ignore_orders_for_item`, `reactivate_ignored_orders_for_item`).
  - В `tg_notifier.py::handle_resolved_event_bytes`: для `reason="dismissed"` защита от гонки `T1 < T2` с `mark_outbid_notified` (отменяем pending-события и удаляем карточку только если ордер всё ещё `alert_dismissed=true`).
- [x] **Тесты и приёмка:** юнит-тесты в `tests/unit/test_tg_formatting.py` и интеграционные регрессии `tests/integration/test_stage58_regressions.py` на `albion_db_test` (3 сценария); `ruff check`, `ruff format --check`, `mypy app` (56 файлов, 0 ошибок), `pytest --cov=app` (**`161 passed`, 79% покрытие**), `Stage 5.8 Code Reviewer` (**`VERDICT: APPROVE`**).

---

### Этап 6 — Мини-форк `albiondata-client` (отдельный репо)
- [x] Форк `ao-data/albiondata-client` → `https://github.com/DaniiilPA/albiondata-client` (`master`, коммиты `55b1760` + харденинг после 2-стороннего Golang-аудита **`26053cd`**, локально в `c:\Users\daniil\Desktop\projects\albiondata-client`): перехват `opAuctionGetMyOpenRequests` / `Offers` / `Auctions` и мутаций `opAuctionCreateRequest` / `CreateOffer` / `ModifyAuction` (`IsFullSnapshot=False`).
- [x] Полный Go-харденинг (`26053cd`): `tryReadTrailingParameterTable` в `parser.go`/`deserializer.go` (ограничение аллокаций + дочитывание `params[253]`/`[255]` после `[]string`), thread-safe `albionState` (`sync.RWMutex`, pointer receivers, `SnapshotIdentity`, защита `CharacterName` в `operationJoinResponse`), корреляция `OperationRequest`↔`Response` и фикс `opCode == 1` (`marketorders.ingest` не дропается, `GetMyOpen*` не падает в публичный fallback, byte-swap `returnCode != 0`), `HasOrdersParam` / `ForcePartial` / page-cap 50, `int64` `MarketOrder.ID`/`Price`, строгая валидация `parseMyOrderJSON`, фикс `createUploaders` (`"noop"`, пробелы, кэш trailing `/`), `CheckRedirect: http.ErrUseLastResponse` + `io.Discard` + вложенная редакция `*url.Error` в `uploader_http.go`, `var version = "dev"` и semver guard в `scripts/build-*.sh`; `go vet` + `go test -race` PASS (0 races), Windows `.exe` пересобран (17.28 MB, `version: dev`), `Stage 6 Go Code Reviewer` (`VERDICT: APPROVE`).
- [x] Живые фиксы по реальным пакетам Albion 2026 (`c617ac9`, `333fd2c`): full-snapshot синк `opAuctionGetMyOpenAuctions (94)` по сторонам `1=offer` / `2=request` с учётом фильтров и пагинации, а также игнорирование запоздалых ретрансмитов `opChangeCluster (41)`, чтобы `LocationId` не откатывался с рынка (`1002`) на город (`1000`). Авто-удаление карточек при перестановке подтверждено вживую на `rapiraprime` (Lymhurst).
- [ ] Живая проверка на обоих ПК (обход 5 городов и нескольких общих/разных аккаунтов, сверка реальных Photon-ответов `opAuctionGetMyOpen*` / `Create*` / `Modify*` с `-debug`: проверить наличие trailing `params[253]`/`[255]`, точные ключи фильтров/пагинации и поведение при одновременных `GetMyOpen*` + `GetOffers`).

---

### Базовая точка для следующих крупных этапов (Checkpoint)

- **Состояние репозиториев:**
  - `AODP_NEWGEN` (`dev` и `main` синхронизированы, рабочий каталог чист) — **Этапы 0–5.8**.
  - `DaniiilPA/albiondata-client` (`master`, `333fd2c`, `albiondata-client.exe` собран).
- **БД и качество:**
  - PostgreSQL 16, Alembic HEAD: **`c4d9e1f2a8b3`** (`stage58_alert_dismissed`); `albion_db_test` мигрирована, тесты изолированы от локального `.env`.
  - `ruff check`, `ruff format --check` (`90 files`), `mypy app` (`56 files`, 0 ошибок), **`161 passed (79% cov)`**.
  - 6-контейнерный стек занимает **~488 МБ RAM** (укладывается в VPS 1 GB RAM / 10–15 GB SSD); локально контейнеры сейчас остановлены (`docker compose up -d` для запуска).
- **Неблокирующие мелочи на заметку:**
  - `tracking_repo.py` (`sync_my_orders`): нажатие `[🗑 Завершить]` *до* отмены ордера на `×` в игре может воскресить ордер, если до снятия прилетит новый снапшот «Мои ордера».
  - `albiondata-client/client/listener.go`: fail-safe `forcePartial = true` при ответе opcode `94` без записи в `pendingAuctions`.
  - Поиск `/book` / `/watch` работает по RU/EN/ID + `6.2`/`@3`; нечёткий поиск / словоформы (`руны`, `релики`, кириллическая `т6.3`) — при необходимости позже.
- **Точки роста под крупные этапы:**
  - Реализация **Этапа 7 (7.1 → 7.2 → 7.3 → 7.4 + финальный аудит 4 субагентами)** — см. детальную дорожную карту ниже.
  - Боевой деплой на 1 GB RAM / 10–15 GB SSD VPS (`README.md`) + живая проверка на 2-м ПК (Этап 6).

---

### Этап 7 — Math Engine, Живая ходка BM, Еда/Соусы, Auth и лёгкий Web UI (План: 4 этапа + Аудит)

> **Согласованные продуктовые инварианты Этапа 7:**
> - **Primary (наравне):** (1) **Плащи под Black Market + «Живая ходка» на двоих** (14 типов, дефолт T5–T6, 2 категории качества `Q1+Q2` и `Q3+Q4`, шкала свежести `15м / 45м`, предупреждение о дрейфе BM); (2) **Рыбные соусы + Еда** (`Chopped Fish` vs buy-ордера рыб T1–T8 + сдвиг `±20`, крафт соуса `RRR 0%` vs покупка, еда с **RRR на базовые продукты и рыбные соусы**, **без RRR на Авалонскую энергию**, серебро/фокус).
> - **Secondary:** **Зачарование** (`96` плащ/оффхенд/голова/ботинки, `192` броня/сумки, `288` 1H, `384` 2H).
> - **Закуп компонентов:** по самому высокому buy-ордеру (`best_buy`) с явным управлением всеми комиссиями (`Премиум`, `+2.5%` buy-order, `4%/8%` BM fast-sell, `6.5%/10.5%` sell-order, кастомные %, налог станка).
> - **Каскад цен:** `0. price_overrides (и опц. tracked_orders BUY)` → `1. PostgreSQL market_orders (<= 24ч)` → `2. AODP REST API по 5 королевским городам (пишется ТОЛЬКО в aodp_price_snapshots, никогда в market_orders)` → `3. needs_input` (Scan Checklist для `albiondata-client` / ручной ввод в ячейке / пропуск). Отсечка мусорных buy-ордеров (`best_buy < 0.25 * sell_min` при наличии адекватных цен); при разбросе `max/min <= 1.35` берётся средняя объективная цена по городам, при `> 1.35` — лучшая объективная с указанием города.
> - **Telegram:** добавляются **ТОЛЬКО** `/food` и `/ench` (никаких `/run` и спам-алертов профита).

#### Этап 7.1 — Чистое ядро математики (`app/core/math_engine/`) + Потоковый парсер рецептов (`items.xml`) — Готово ✅
- [x] **Чистое ядро (`app/core/math_engine/`, `Decimal`/целое серебро, 0 фреймворков/БД/HTTP/JWT):**
  - `types.py`: иммутабельные `@dataclass(frozen=True, slots=True)` (`MarketTaxConfig`, `CityQuote`, `ComponentPriceQuote`, `BmOrderLevel`, `BmBucketEvaluation`, `IngredientNeed`, `CraftRecipeSpec`, `ShoppingEntry`, `RunDriftStatus`).
  - `economics.py`: `resolve_objective_buy_price` (отсечка мусора `< 0.25 * sell_min` с кросс-городским fallback `ref_sell_min` / `max_buy`, средняя при `raw_spread <= 1.35`, лучшая при `> 1.35`, `needs_input` при пустом/мусорном рынке), налоги/комиссии (`+2.5%`, `4%/8%`, `6.5%/10.5%`, кастомные %), `effective_recipe_cost` (RRR строго для `returnable=True`), `station_usage_fee`, `evaluate_bm_fast_sell_bucket` (`q1_q2` и `q3_q4` с лесенкой уровней), `classify_bm_freshness` (`<=15м` fresh / `15–45м` warn / `>45м` stale / unverified).
  - `capes.py`: все **14 типов плащей** (проверено по живому `ao-bin-dumps/items.xml`: 5 городских фракций + 5 моб-плащей + Avalonian `×15` энергии + Brecilien `CAPEITEM_FW_BRECILIEN` / `QUESTITEM_TOKEN_MISTS` + Caerleon + Smuggler), динамическое программирование базового плаща (покупка `.0`, `min(покупка, зачар)` для `.1–.3`) и фракционного (Путь A vs Путь B с автоматическим обходом ветки при нехватке цены), агрегация суммарного списка закупки ходки + расчёт дрейфа BM.
  - `cooking.py`: таблица выходов филе 16 обычных рыб `T1–T8` (пресноводные + морские, `1,2,3,4,6,8,10,14`) + `T1_FISHCHOPS` (buy/sell) + ручной сдвиг цены филе (`±20`), соусы `T1_FISHSAUCE_LEVEL1..3` (`15/45/135` филе + `1/3/9` `T1_SEAWEED`, RRR `0%` vs покупка buy-ордером), расчёт любого рецепта еды `.0–.3` (**RRR на соусы и базовые продукты, без RRR на Авалонскую энергию**), лучший город продажи, чистый профит, ROI % и серебро за 1 фокус.
  - `enchanting.py`: слоты `96 / 192 / 288 / 384`, авто-определение слота по `unique_name` (с исключением `_BP` и `_ARTEFACT_`), расчёт `.0→.1`, `.1→.2`, `.2→.3`, `.0→.3` и сравнение с рынком.
  - `recipe_parser.py`: потоковый `parse_items_xml_recipes(stream)` на `xml.etree.ElementTree.iterparse(..., events=("start", "end"))` с отслеживанием `root`/глубины и очисткой `elem.clear()` + `root.clear()` на каждом верхнем узле (`< 25 MB RAM`), извлечение `MEAL_*`, `FISHSAUCE_*`, `CAPEITEM_*`, `CAPE` с флагом `returnable = (maxreturnamount != "0")`, поддержкой `enchantmentlevel` на `<craftresource>` и безусловным 2-м проходом для расчёта `item_value`.
- [x] **БД, миграция №1 и синк рецептов:**
  - `app/db/models/math.py` (`CraftingRecipe`) + экспорт в `app/db/models/__init__.py` + обратимая миграция Alembic `c09d1464f9c1_stage71_crafting_recipes.py` (`upgrade → downgrade -1 → upgrade` проверено на `albion_db_test`).
  - `app/infra/dumps_fetcher.py` (потоковая загрузка `ao-bin-dumps/items.xml` через `SpooledTemporaryFile` 2 MB), `app/repositories/math_repo.py` (`upsert_recipes`, `list_recipes`, `get_recipe`, `count_recipes`), `app/services/catalog_service.py`, `scripts/sync_catalog.py` (`--recipes-only` / `--skip-recipes`).
- [x] **Тесты и приёмка 7.1:** `tests/unit/test_math_{economics,capes,cooking,enchanting}.py`, `tests/unit/test_recipe_parser.py`, `tests/integration/test_stage71_regressions.py`; `ruff check` (с `S`), `ruff format --check` (104 файла), `mypy app` (64 файла, 0 ошибок), `pytest --cov=app` (**`180 passed`, 81% покрытие**), `Stage 7.1 Code Reviewer` (**`VERDICT: APPROVE`**).

#### Этап 7.2 — `PriceResolver`, `AodpRestClient`, «Живая ходка» и JSON API (`/api/v1/math/*`) — Готово ✅
- [x] **Конфиг, БД и миграция №2 (`app/core/config.py`, `.env.example`, `app/db/models/math.py`):**
  - Настройки: `AODP_REST_BASE_URL` (с авто-выводом по `ALBION_SERVER`), `MATH_COMPONENT_STALE_HOURS=24`, `MATH_BM_FRESH_MINUTES=15`, `MATH_BM_WARN_MINUTES=45` (валидация `warn >= fresh`), `AODP_FALLBACK_COOLDOWN_SECONDS=300`, `AODP_SNAPSHOT_TTL_DAYS=7`.
  - Обратимая миграция Alembic `78c5fed162fd_stage72_math_pricing_and_craft_run.py`: `price_overrides`, `craft_run_items` (с `quality_bucket IN ('q1_q2','q3_q4')`), `aodp_price_snapshots` (`upgrade → downgrade -1 → upgrade` проверено на `albion_db_test`).
- [x] **Инфра и батч-репозитории:**
  - `app/infra/aodp_rest_client.py`: `AodpPriceFetcherProtocol` + `AodpRestClient` (`httpx`, чанкинг URL `<= 2500`, таймаут 15с, `UpstreamServiceError` 502/503 на сетевые/HTTP/JSON ошибки, валидация строк/длин/`INT64`, изоляция от `market_orders`, `90%` покрытие).
  - `app/repositories/market_repo.py`: батч-запросы `get_top_of_book_batch`, `get_bm_buy_orderbooks_batch`, `get_daily_volumes_batch` (0 N+1).
  - `app/repositories/math_repo.py`: CRUD оверрайдов, ходки (с `Decimal` `ROUND_HALF_UP` пересчётом профита и `INT64`-защитой), кэша `aodp_price_snapshots` + TTL-чистка старых снапшотов подключена в суточный cleanup `app/workers/nats_ingestor.py`.
- [x] **Схемы, Сервис и JSON API:**
  - `app/schemas/math.py`: строгие Pydantic v2 DTO (`StringConstraints(strip_whitespace=True, min_length=1)`, 0 мутабельных дефолтов, `100%` покрытие).
  - `app/services/math_service.py`: `MathService` + 3-ступенчатый `PriceResolver` (`override → my_buy_order Q1 → Postgres Q1 <=24ч → aodp_price_snapshots Q1 <=24ч → needs_input`), `AodpCooldownTracker` + DB cooldown, Scan Checklist, расчёт 14 плащей BM (`q1_q2`/`q3_q4`, `15м/45м`, дрейф BM), Еда/Соусы (с корректной атрибуцией `Craft Sauce`), Зачарование (`96/192/288/384`), «Текущая ходка» и поиск предметов.
  - `app/api/math.py`, `app/api/dependencies.py`, `app/main.py`: `/api/v1/math/{capes-bm,cooking,enchant,refresh-aodp,run,run/items,overrides,items/search}`.
- [x] **Тесты и приёмка 7.2:** `tests/unit/test_aodp_rest_client.py` (включая `httpx.MockTransport` на 429/HTML/oversized), `tests/integration/test_stage72_regressions.py` (3-уровневый каскад + защита от Q5 buy-ордера, мок `AodpRestClient`, отсутствие записей в `market_orders`, cooldown, TTL-чистка, полный цикл ходки и дрейф BM); `ruff check` (с `S`), `ruff format --check` (110 файлов), `mypy app` (68 файлов, 0 ошибок), `pytest --cov=app` (**`186 passed`, 79% покрытие**), `Stage 7.2 Code Reviewer` (**`VERDICT: APPROVE`**).

#### Этап 7.3 — Полноценная Auth-подсистема (`Access + Refresh JWT` в `HttpOnly` cookies) — Готово ✅
- [x] **Зависимость, конфиг и крипто (`requirements.txt`, `app/core/config.py`, `.env.example`, `app/core/security.py`):**
  - Добавлен `PyJWT==2.15.1` в `requirements.txt`.
  - Настройки: `JWT_SECRET_KEY` (в `ENV=prod` запрещён дефолтный/плейсхолдерный ключ, мин. 32 символа), `ACCESS_TOKEN_EXPIRE_MINUTES=15`, `REFRESH_TOKEN_EXPIRE_DAYS=14`, `REFRESH_TOKEN_RETENTION_DAYS=7`, `AUTH_LOGIN_MAX_ATTEMPTS=5`, `AUTH_LOGIN_WINDOW_SECONDS=900`.
  - `app/core/security.py`: `hash_password`/`verify_password` (`hashlib.scrypt` + `hmac.compare_digest` + статический `_DUMMY_SCRYPT_HASH`), HS256 JWT access token (`jwt` разрешён строго только здесь), генерация 384-битного и SHA-256 хеш refresh token, double-submit CSRF-токен.
- [x] **БД, миграция №3, AuthService, API и CLI:**
  - `app/db/models/auth.py` (`User`, `RefreshToken` с `family_id`, `token_hash`, `revoked_at`, `expires_at`) + `created_by`/`updated_by` в `craft_run_items` и `price_overrides` + обратимая миграция Alembic `c0a578656072_stage73_auth_users_and_refresh_tokens.py` (`upgrade → downgrade -1 → upgrade` проверено на `albion_db_test`).
  - `app/repositories/auth_repo.py` (CRUD юзеров с валидацией длины имени `2..64`, `FOR UPDATE` ротация refresh-токена, **family revocation при reuse отозванного токена**, TTL-чистка истёкших/отозванных токенов строго после `expires_at < now`, подключённая в `nats_ingestor.py`).
  - `app/schemas/auth.py`, `app/services/auth_service.py` (атомарный pre-`await` sliding-window `LoginRateLimiter` с раздельными IP/user картами и защитой активных блокировок от вытеснения; off-loop `scrypt` через `asyncio.to_thread` + `Semaphore(2)`).
  - `app/api/auth.py`: `POST /api/v1/auth/{login,refresh,logout,logout-all}`, `GET /api/v1/auth/me` (`HttpOnly; SameSite=Lax` для access, `HttpOnly; SameSite=Strict; Path=/api/v1/auth` для refresh, `Secure` в `ENV=prod`, double-submit `albion_csrf_token`, `Cache-Control: no-store`, доверенная проверка прокси + правый `X-Forwarded-For`, очистка cookies и commit family revocation при 401 refresh).
  - Закрытие всех `/api/v1/math/*` через `get_current_user` + `verify_csrf` на мутации, запись `created_by`/`updated_by` из `current_user.username`.
  - `scripts/manage_users.py`: CLI `create` / `set-password` / `deactivate` / `activate` / `list`.
- [x] **Тесты и приёмка 7.3:** `tests/unit/test_security.py`, `tests/integration/test_stage73_auth_regressions.py` (login, cookie-флаги `dev`/`prod`, 401 очистка, refresh rotation, reuse family revocation, CSRF 403, rate-limit 429, защита `X-Forwarded-For`, `logout-all`, TTL retention, fail-closed prod JWT secret, 401 на `/api/v1/math/*`); `ruff check` (с `S`), `ruff format --check` (118 файлов), `mypy app` (74 файла, 0 ошибок), `pytest --cov=app` (**`195 passed`, 80% покрытие**), `Stage 7.3 Security Code Reviewer` (**`VERDICT: APPROVE`**).

#### Этап 7.4 — Лёгкий Web UI (`/dashboard` + `/login`), `Caddyfile` и Telegram `/food` + `/ench` — Готово ✅
- [x] **Web UI (`requirements.txt`, `app/api/dashboard.py`, `app/main.py`, `app/web/templates/`, `app/web/static/`):**
  - Добавлен `Jinja2==3.1.6` в `requirements.txt`; в `app/api/dashboard.py` — `jinja2.Environment(..., autoescape=True)`, строгий CSP (`script-src 'self'`, без `'unsafe-inline'`), `X-Frame-Options: DENY`, `Cache-Control: no-store`, строгий allowlist `_ALLOWED_NEXT_PATHS` против open-redirect.
  - Страницы `/login` и `/dashboard/{capes,cooking,enchant,overrides}` (`app/web/templates/{login,base,capes,cooking,enchant,overrides}.html`, `app/web/static/{dashboard.css,dashboard.js}`): 0 сырого `.innerHTML` (сборка DOM через `el()` + `textContent`), дедуплицированный тихий авто-рефреш `access_token` (`activeRefreshPromise`) на `401`, передача `X-CSRF-Token` на все мутации:
    - `capes.html`: Primary #1 — фильтры + комиссии, копирование имени (`RU`/`EN`), прогресс сканов BM, 2 колонки BM (`Q1+Q2` и `Q3+Q4`), светофор `15м/45м`, раскрытие компонентов с инлайн-вводом цены и лесенкой BM (локальный кэш `lastCapesData`), закреплённая панель «Текущая ходка» (автообновление 3с с защитой `runLoading`/`runRequestSeq` и защитой активного `<input>`, автор `daniil`/`friend`, предупреждения дрейфа BM, суммированный список закупки), Scan Checklist + кнопка AODP API.
    - `cooking.html`: Primary #2 — блок «Филе и Соусы» (`Chopped Fish` vs рыбы `T1–T8` + кнопки `-20 / +20`) + таблица блюд (Авалонский омлет 7.0–7.3 в топе + поиск всех блюд, RRR, налог станка, лучший город продажи, серебро/фокус, инлайн-ввод цен).
    - `enchant.html`: Secondary — слоты `96 / 192 / 288 / 384`, поиск предмета или своя цена, таблица `.0→.3`.
    - `overrides.html`: управление командными оверрайдами цен.
- [x] **Prod-роутинг и Telegram (`Caddyfile`, `app/core/tg_formatting.py`, `app/workers/tg/handlers/market.py`, `app/workers/tg_notifier.py`):**
  - `Caddyfile`: открыты `/login`, `/dashboard`, `/dashboard/*`, `/static/*`, `/api/v1/auth/*`, `/api/v1/math/*` (помимо `/health` и `/*/*.ingest`); `/docs`, `/openapi.json` и внутренние `/api/v1/{market,tracked-orders}/*` по-прежнему `404`; редакция секретного URI в логах сохранена.
  - Telegram: добавлены **ТОЛЬКО** `/food [запрос]` (соусы + Авалонский омлет 7.0–7.3 / выбранное блюдо) и `/ench <слот или предмет> [тир] [цена]` (`96/192/288/384`, явная валидация `T4–T8`), зарегистрированы в `bot.set_my_commands`, без `/run` и лишних алертов.
- [x] **Тесты и приёмка 7.4:** `tests/unit/test_tg_formatting.py`, `tests/integration/test_stage74_regressions.py` (редиректы `/login`/`/dashboard`, защита от open-redirect, XSS-экранирование, CSP/no-store заголовки, проверка 0 `.innerHTML`, `Caddyfile`, Telegram `/food` и `/ench`); `docker compose --profile prod config --quiet` PASS, `ruff check` (с `S`), `ruff format --check` (120 файлов), `mypy app` (75 файлов, 0 ошибок), `pytest tests/unit -q` (`130 passed`), `pytest --cov=app` (**`199 passed`, 80% покрытие**), `Stage 7.4 Code Reviewer` (**`VERDICT: APPROVE`**).

#### Финальный мульти-субагентный аудит (после Этапа 7.4) — Готово ✅
- [x] Проведены 4 независимых read-only аудита параллельно (результат: **0 BLOCKER**, 19/19 JS↔API контрактов совпадают, крипто/Auth/XSS/Caddy/pool чистые; все находки HIGH + MEDIUM + LOW разложены по **3 компактным этапам: 7.5, 7.6 и 7.7**):
  1. **Domain & Math Auditor** — 0 BLOCKER, 4 HIGH, 5 MEDIUM, 4 LOW.
  2. **Security & Auth Auditor** — 0 BLOCKER, 0 HIGH, 4 MEDIUM, 5 LOW.
  3. **DB, Performance & 1 GB VPS Auditor** — 0 BLOCKER, 2 HIGH, 4 MEDIUM, 2 LOW.
  4. **Real Player UX & E2E Flow Auditor** — 0 BLOCKER, 5 HIGH, 4 MEDIUM, 1 LOW.

#### Этап 7.5 — Post-Audit Hardening (1/3): Математика и актуальность цен (AODP / BM / Еда / Зачар / Ходка) — Готово ✅
- [x] **Свежесть цен AODP и защита от призраков на BM (`app/repositories/market_repo.py`, `app/services/math_service.py`):**
  - **AODP quote timestamps (HIGH):** в `resolve_component_prices()` игнорируются `snap.buy_price_max` при `buy_price_max_at is None` или `< cutoff`; в `_resolve_sell_quotes_batch()` игнорируются `snap.sell_price_min` при `sell_price_min_at is None` или `< cutoff` (`fetched_at` остался строго для cooldown).
  - **BM ghost orders vs `🟢 fresh` (HIGH):** в `get_bm_buy_orderbooks_batch()` добавлено ограничение `updated_at >= cutoff` (`max_age_hours=24`); добавлен `_filter_bm_orders_for_scan()` (`_BM_SCAN_COHERENCE_WINDOW = 5m`), исключающий старых Q2/Q4 NATS-призраков под бейджем `🟢 fresh` в `calculate_capes_bm()`, `calculate_enchant()` (`bm_fast_sell`) и `get_craft_run()`.
- [x] **Точность доменной экономики и плащей (`app/core/math_engine/{types,economics,capes}.py`, `app/schemas/math.py`, `app/services/math_service.py`, `app/api/math.py`):**
  - **Путь A vs Путь B в плащах (HIGH):** в `capes.py` разведены `path_a_cost` (прямая покупка `T{t}_CAPE@{e}` + герб + сердца/энергия + опц. налог станка) и `path_b_cost` (зачар `prev_faction + 96*mat`, без второго налога станка); `craft_method = "enchant_faction"` честно выбирается, когда зачар дешевле прямой покупки `.E`-базы.
  - **Разбивка `Q1` vs `Q2` и `Q3` vs `Q4` на BM (LOW):** в `BmBucketEvaluation` / `BmBucketDTO` добавлены `q_low_profitable_qty` и `q_high_profitable_qty`.
  - **Опциональный налог станка Toolmaker на фракционных плащах (LOW):** добавлены `cape_station_fee_per_100: int = 0` (`GET /api/v1/math/capes-bm` → `MathService.calculate_capes_bm()` → `evaluate_faction_cape_chain()`) и `station_fee` в `FactionCapeEval`/`CapeBmRowDTO` с чтением `item_value` из `crafting_recipes`.
  - **Защита buy-ордеров от одиночного тролль-sell в одном городе (LOW):** в `economics.py::_is_outlier_buy_quote()` используется `min(local_sell, ref_sell_min)` при наличии обоих значений.
- [x] **Рецепты `items.xml`, Еда, Соусы и Фокус (`app/core/math_engine/{recipe_parser,cooking}.py`, `app/schemas/math.py`, `app/services/math_service.py`, `app/api/math.py`):**
  - **Рекурсивный `item_value` в `recipe_parser.py` (HIGH):** во 2-м проходе реализовано рекурсивное мемоизированное вычисление `item_value` с защитой от циклов across промежуточных крафтов (`T1_FISHSAUCE_LEVEL1..3`, мука/масло/хлеб при `itemvalue="0"`), без слепого наследования `.0` `explicit_iv` на `<enchantment>`.
  - **Уважение ручного оверрайда на рыбные соусы (MEDIUM):** в `evaluate_sauces()` ручной `source="override"` имеет приоритет над авто-крафтом соуса; в `calculate_cooking()` `ing_unit_price` предпочитает сырую рыночную цену вместо пост-комиссионной цены крафта.
  - **Отсечка аномальных цен продажи блюд (MEDIUM):** в `evaluate_cooking_recipe()` добавлен `_filter_high_sell_outliers()` (`> 2.5 * median` при `>= 3` валидных городах).
  - **Фокус / спека (`focus_cost_efficiency`) и честный `amount_crafted` (MEDIUM):** добавлены `effective_focus_cost()` (`base_focus * 0.5 ** (fce / 10000)`), query-параметры `focus_cost_efficiency` и `use_focus` в `GET /api/v1/math/cooking`, а также `base_crafting_focus` и `effective_focus_cost` в `CookingDishRowDTO`.
- [x] **Зачарование и дрейф «Текущей ходки» (`app/core/math_engine/enchanting.py`, `app/services/math_service.py`):**
  - **Переход `.0 → .2` и фильтр инструментов (HIGH + LOW):** добавлен `(0, 2)` в `evaluate_enchanting()`, исключены `_TOOL_` и `_GATHERER_` в `detect_enchant_slot()`, добавлен `target_prices_by_enchant`.
  - **Качество `Q1` и реальный `BM Fast-Sell` в зачаре (HIGH + MEDIUM):** в `calculate_enchant()` передаётся `quality=1` в `_resolve_sell_quotes_batch()`, а при `sell_tax_mode == "bm_fast_sell"` целевые цены берутся из живых BM (`3003`) `Q1` buy-ордеров.
  - **Живой дрейф и суммирование дублей в «Текущей ходке» (MEDIUM):** в `get_craft_run()` дрейф считается по живой себестоимости из `comp_quotes` + `components_json` (фоллбэк на `expected_unit_cost`) с суммированием некрафченных количеств по `(item_id, quality_bucket)` across rows.
- [x] **Тесты и приёмка 7.5:** обновлены `tests/unit/test_math_{economics,capes,cooking,enchanting}.py`, `tests/unit/test_recipe_parser.py`, добавлены интеграционные регрессии `tests/integration/test_stage75_regressions.py` на `albion_db_test`; `ruff check` (с `S`), `ruff format --check` (121 файл), `mypy app` (75 файлов, 0 ошибок), `pytest tests/unit -q` (`134 passed`), `pytest --cov=app` (**`208 passed`, 80% покрытие**), `Stage 7.5 Code Reviewer` (**`VERDICT: APPROVE`**).

#### Этап 7.6 — Post-Audit Hardening (2/3): 1 GB VPS, БД-транзакции, Auth/Security и `Caddyfile` — Готово ✅
- [x] **1 GB RAM VPS и Docker-бюджет (`docker-compose.yml`, `app/services/auth_service.py`):**
  - **Балансировка `mem_limit` <= 896 МБ (HIGH):** `postgres: 256m`, `api: 192m`, `ingestor: 128m`, `notifier: 128m`, `watcher: 112m`, `caddy: 48m` (с `GOMEMLIMIT: 32MiB`), `nats: 32m` (итого `896m` вместо `1056m`).
  - **Облегчение пиков `api` (HIGH):** снижен `_SCRYPT_SEMAPHORE = asyncio.Semaphore(1)` (16 MiB пик вместо 32 MiB); healthcheck `api` переведён с `urllib.request` на минимальный `socket` HTTP-запрос (`~5 МБ` вместо `~25 МБ`).
- [x] **Транзакции БД, пул соединений и производительность SQL (`app/api/math.py`, `app/services/{math_service,auth_service,catalog_service}.py`, `app/infra/aodp_rest_client.py`, `app/repositories/{market_repo,catalog_repo,math_repo,auth_repo}.py`, `app/workers/tg/handlers/market.py`):**
  - **Нет открытой транзакции во время AODP REST HTTP (HIGH):** в `MathService.refresh_missing_from_aodp()` транзакция/коннект БД освобождается (`release_read_transaction`) до внешнего `aodp_client.fetch_prices(...)`; в `AodpRestClient` введён общий wall-clock лимит (`max_total_seconds=25.0`, HTTP `504` при превышении).
  - **In-flight защита cooldown и лимит тела ответа AODP (MEDIUM):** добавлен атомарный in-flight трекинг (`claim_inflight` / `release_inflight`) в `AodpCooldownTracker` против дублей при параллельных запросах; `AodpRestClient` стримит чанки ответа и режет тело `> 4 MiB` (`502`) до декодирования JSON.
  - **Нет открытой транзакции во время `scrypt` и `items.xml` (MEDIUM):** `AuthService.login()` освобождает read-only транзакцию до ожидания `_SCRYPT_SEMAPHORE`; `CatalogService.sync_all()` освобождает память и коммитит `items`/`locations` до скачивания `items.xml`.
  - **Индексный seek `get_daily_volumes_batch` (MEDIUM):** добавлен `MarketHistory.quality.in_((1, 2, 3, 4, 5))` в `WHERE` для прямого seek по составному PK с нулевым ростом диска.
  - **Батчинг `/book` и чанкинг `catalog_repo` (LOW):** Telegram `/book` переведён на батч `MarketRepository.get_top_of_book_batch` (1–2 запроса вместо 16–32 с сохранением `[все кач.]`, безопасного `spread` и `min(updated_at)`); добавлен чанкинг по `500` элементов в `CatalogRepository.get_items_by_unique_names`.
- [x] **Security, Auth, `token_version` (Alembic), CLI и `Caddyfile` (`app/db/models/auth.py`, `alembic/versions/4825075ed0be_stage76_user_token_version.py`, `app/core/{config,security}.py`, `.env.example`, `app/repositories/auth_repo.py`, `app/services/auth_service.py`, `app/api/{auth,math}.py`, `scripts/manage_users.py`, `app/workers/tg_notifier.py`, `Caddyfile`):**
  - **`LoginRateLimiter` без удалённого DoS-лока аккаунта (MEDIUM):** строгий лимит (`AUTH_LOGIN_MAX_ATTEMPTS = 5 / 15m`) переведён на `(client_ip, username)` рядом с per-IP бакетом и глобальным предохранителем по логину (`>= 30`); `clear()` очищает `(client_ip, username)` и возвращает только 1 попытку в общие бакеты.
  - **`TRUSTED_PROXY_IPS` и multi-header `X-Forwarded-For` (MEDIUM):** добавлен `TRUSTED_PROXY_IPS` в `Settings` и `.env.example`; `app/api/auth.py::_client_ip()` склеивает `request.headers.getlist("x-forwarded-for")`, идёт справа налево пропуская доверенные сети и валидирует хопы через `ipaddress.ip_address(...)` (фоллбэк на `peer`).
  - **Мгновенный отзыв access JWT через `users.token_version` (LOW):** добавлен `token_version INTEGER NOT NULL DEFAULT 1` в `users` + обратимая миграция Alembic `4825075ed0be` (`upgrade → downgrade -1 → upgrade` проверено на `albion_db_test`); `tv` проверяется в `authenticate_access_token()` и атомарно инкрементируется на `logout-all`, `manage_users.py set-password` и `deactivate`.
  - **Прочий hardening (LOW):** `Cache-Control: no-store` на `POST /logout` и `POST /logout-all`; `force=True` в `POST /api/v1/math/refresh-aodp` разрешён только для `role == "admin"` (`403` для `member`); `--password` в `scripts/manage_users.py` заменён на `--password-stdin` (+ интерактивный `getpass`); `AllowedChatsMiddleware` зарегистрирован как `.outer_middleware(...)` в `tg_notifier.py`.
  - **`Caddyfile` (MEDIUM + HIGH prep):** добавлены `Strict-Transport-Security "max-age=31536000; includeSubDomains"`, `X-Content-Type-Options "nosniff"`, редакция `request>headers>X-Csrf-Token` и `Cookie` в access-логах, и `path /` (под редирект корня в Этапе 7.7).
- [x] **Тесты и приёмка 7.6:** добавлены `tests/integration/test_stage76_regressions.py` + расширены `tests/unit/{test_security,test_aodp_rest_client}.py`; обратимость Alembic `4825075ed0be` проверена на `albion_db_test`, `docker compose --profile prod config --quiet` PASS, `ruff check` (с `S`), `ruff format --check` (122 файла), `mypy app` (75 файлов, 0 ошибок), `pytest tests/unit -q` (`136 passed`), `pytest --cov=app` (**`215 passed`, 81% покрытие**), `Stage 7.6 Code Reviewer` (**`VERDICT: APPROVE`**).

#### Этап 7.7 — Post-Audit Hardening (3/3): Web UI UX, Поиск, Telegram `/food` + `/ench`, Root `/` и `README.md` — Готово ✅
- [x] **Cooking Web UI, Поиск и полный AODP Checklist (`app/core/catalog_parser.py`, `app/services/math_service.py`, `app/schemas/math.py`, `app/web/templates/cooking.html`, `app/web/static/dashboard.js`):**
  - **Умный поиск блюд (HIGH):** в `calculate_cooking()` фильтрация `query` переведена на `parse_item_search_query(query)` (поддержка `омлет 7.2`, `рагу 8.1`, `T7_MEAL_...`, одиночного тира `4..8` и кириллической `Т/т`, RU/EN); возвращается `total_recipes`, отличающий пустой каталог (`0`) от `0` совпадений по фильтру.
  - **Полный AODP-чеклист Еды (HIGH):** в `CookingResponse.missing_aodp_item_ids` включены недостающие 16 рыб `T1–T8`, `T1_FISHSAUCE_LEVEL1..3`, `T1_FISHCHOPS`, `T1_SEAWEED`, недостающие ингредиенты блюд и блюда с пустым `best_sell_price`, чтобы кнопка **«Дотянуть из AODP»** заполняла и таблицу рыб, и сравнение соусов, и профит блюд.
  - **UX Еды и Соусов (MEDIUM + LOW):** добавлены переключатель **Фокус** (`#cook-use-focus`, авто-пресет RRR `47.9 ↔ 15.2`) + поле **Спека (FCE)** (`#cook-fce`); кнопка сброса `filletDelta` (`0`); колонка **Город** (`opt.location_name`) и локализованное имя лучшей рыбы в `fillet-summary`; строка `T1_SEAWEED` (`seaweed_quote`) + инлайн-оверрайд в блоке соусов; динамический батч `×{amount_crafted}` вместо захардкоженных `(10 шт / 1 шт)`.
- [x] **Enchanting Web UI и Telegram `/ench` + `/food` (`app/web/templates/enchant.html`, `app/web/static/dashboard.js`, `app/core/catalog_parser.py`, `app/core/tg_formatting.py`, `app/workers/tg/handlers/market.py`):**
  - **Вкладка Зачарования (HIGH):** при смене `#ench-tier` сбрасывается выбранный `#ench-item-id` (без смешивания рун разных тиров); при выборе предмета из поиска сбрасывается `#ench-base-price` и фильтруются только зачаровываемые `T4–T8` (`enchant_slot !== null`, дедуп по базовому ID); рендерится `.0 → .2`; добавлены кнопка **«Дотянуть из AODP»** (по актуальному `#ench-tier` + выбранный предмет `.0–.3`) и галочка **«Мои buy-ордера»**.
  - **Telegram `/ench` и `/food` (HIGH + MEDIUM):** добавлен `parse_silver_input()` (поддержка `135 000`, `1 250 000`), `_extract_ench_item_query_and_price()` корректно различает одиночный тир `4..8` и 3-значную/тысячную цену (`сапоги 5 750`, `броня 6 135 000`, `броня 6 000 000`); кандидаты фильтруются строго по `4 <= tier <= 8` и `detect_enchant_slot(...) is not None` (с приоритетом `enchant == 0`); `format_enchant_card()` выводит и `выгода`, и `профит` после налога; `format_food_card()` выводит динамический батч `(×{amount_crafted})` и отличает пустой поиск от пустой БД (`total_recipes`).
- [x] **Web UI мульти-вкладки, удобство и `/dashboard/overrides` (`app/web/static/{dashboard.js,dashboard.css}`, `app/web/templates/overrides.html`, `app/schemas/math.py`, `app/services/math_service.py`):**
  - **Кросс-вкладочный refresh (MEDIUM):** `POST /api/v1/auth/refresh` сериализован через `navigator.locks.request("albion-auth-refresh", ...)` + `localStorage` окно переиспользования (`10s`), с `force=true` на `/login` и сбросом метки при `401`/выходе (0 ложных family revocation и 0 циклов редиректов).
  - **Удобство работы и защита от мискликов (MEDIUM + LOW):** авто-пересчёт на `change` селектов/чекбоксов и `Enter` в инпутах (`capes`, `cooking`, `enchant`); `window.confirm(...)` на **«Очистить ходку»**; дизейбл **`+ В ходку`** на время POST; `extractErrorMessage()` читает и `data.message`, и `data.detail` (строка/список валидации); в раскрытии плаща — заглушка `"Нет прибыльных ордеров на BM"`, `path_a_cost` / `path_b_cost`, разбивка `Q1/Q2` (`Q3/Q4`) и `drift.current_best_buy` в ходке.
  - **Вкладка `/dashboard/overrides` (MEDIUM):** добавлен автопоиск предмета через `/api/v1/math/items/search` (`#ov-item-search`), локализованные названия предметов и городов (`display_name_ru`/`en`, `location_name` в `PriceOverrideResponse`) и явная подсказка, что оверрайды применяются к ценам закупки компонентов.
- [x] **Root `/` и актуальный Day-0 `README.md` (`app/api/dashboard.py`, `README.md`):**
  - Добавлен `GET /` → `303 /dashboard/capes` в `app/api/dashboard.py`.
  - Обновлён `README.md`: бюджет `896m`, `1–2 GB swap`, `JWT_SECRET_KEY`, `TRUSTED_PROXY_IPS`, `python -m scripts.sync_catalog`, `python -m scripts.manage_users create ... --password-stdin`, маршруты Web UI и `Caddyfile`, Telegram `/food` и `/ench`, TTL-чистка `aodp_price_snapshots` и `refresh_tokens`.
- [x] **Тесты и приёмка 7.7:** добавлен `tests/integration/test_stage77_regressions.py` + расширены `tests/unit/{test_tg_formatting,test_catalog_parsing}.py`; `docker compose --profile prod config --quiet` PASS, `ruff check` (с `S`), `ruff format --check` (123 файла), `mypy app` (75 файлов, 0 ошибок), `pytest tests/unit -q` (`137 passed`), `pytest --cov=app` (**`219 passed`, 80% покрытие**), обновлённый adversarial read-only `Stage 7.7 Adversarial Code Reviewer` (**`VERDICT: APPROVE`** после фикса 1 `HIGH` в парсере `/ench` и 2 `NIT`).

#### Этап 7.8 — Финальный Adversarial Polish (по итогам обновлённого ревью 7.5–7.7 и лайтового E2E-аудита) — Готово ✅
- [x] **Auth TOCTOU, порядок блокировок, IPv4-mapped IPv6 и CLI (`app/repositories/auth_repo.py`, `app/services/auth_service.py`, `app/api/auth.py`, `scripts/manage_users.py`):**
  - Добавлены `AuthRepository.get_user_by_id_fresh(..., for_share=False)` (`populate_existing=True` + опц. `FOR SHARE`) и `get_refresh_token_user_id_by_hash()`.
  - `AuthService.login()` перечитывает свежую строку `User` (`FOR SHARE`) после `scrypt` и сверяет `is_active` и `password_hash`, исключая TOCTOU-гонку с `deactivate`/`set-password`/`logout-all`.
  - `AuthService.refresh()` выравнивает порядок блокировок (`users FOR SHARE` → `refresh_tokens FOR UPDATE`) с `logout_all()` / `set-password` под `READ COMMITTED`.
  - В `app/api/auth.py` добавлен `_parse_normalized_ip()` с разворотом IPv4-mapped IPv6 (`::ffff:x.x.x.x`); в `scripts/manage_users.py set-password` освобождается read-транзакция до `getpass`, пароль хешируется вне транзакции, `now` берётся перед записью.
- [x] **Медианная защита от спайков `sell`/`buy`, zero-copy AODP и timestamp сторон (`app/core/math_engine/economics.py`, `app/infra/aodp_rest_client.py`, `app/services/math_service.py`):**
  - В `economics.py`: `ref_sell` считается по медиане при `>= 3` городах (фоллбэк `min` для 1–2 городов); при `sell_ref < buy_anchor` (`ref_buy` медиана при `>= 3` городах или `max_buy` для `< 3` только при реальном инвертированном стакане `0 < sell < buy`) мусорные buy-ордера отсекаются, но одиночный завышенный buy-спайк не способен выкинуть нормальные города.
  - В `aodp_rest_client.py`: `json.loads(buf)` напрямую по `bytearray` без лишней 4 MiB копии; в `math_service.py`: `buy_updated_at` / `sell_updated_at` в `resolve_component_prices()` и `_resolve_sell_quotes_batch()`.
- [x] **Поиск `/dashboard/enchant` и UI polish (`app/repositories/catalog_repo.py`, `app/services/math_service.py`, `app/api/math.py`, `app/web/static/dashboard.js`):**
  - Добавлены query-параметры `base_only: bool = False` (пропускается при сыром `@` в запросе) и `min_tier: int | None = None` в `GET /api/v1/math/items/search`; автопоиск `/dashboard/enchant` запрашивает `limit=50&base_only=true&min_tier=4`.
  - В раскрытии блюда Cooking рядом с `Craft Sauce` выводится `· эфф. <effective_buy_price>`; кнопки **«Дотянуть из AODP»** дизейблятся на время HTTP-запроса на всех 3 вкладках (`capes`, `cooking`, `enchant`).
- [x] **Тесты и приёмка 7.8:** добавлен `tests/integration/test_stage78_regressions.py` + расширены `tests/unit/{test_math_economics,test_security}.py`; `ruff check` (с `S`), `ruff format --check` (124 файла), `mypy app` (75 файлов, 0 ошибок), `pytest tests/unit -q` (`137 passed`), `pytest --cov=app` (**`221 passed`, 81% покрытие**), `Stage 7.8 Adversarial Code Reviewer` (**`VERDICT: APPROVE`** после фикса `HIGH` на одиночном buy-спайке, `MEDIUM` и 3 `NIT`).

#### Повторный глубокий 4-субагентный аудит (после Этапа 7.8) — Готово ✅
- [x] Проведены 4 параллельных read-only аудита ветки `dev` (`6e654cb`):
  1. **Code Quality & Security Auditor** — 0 BLOCKER, 2 HIGH, 3 MEDIUM, 3 LOW.
  2. **Logical Consistency & Contract Auditor** — 0 BLOCKER, 1 HIGH, 3 MEDIUM, 4 LOW.
  3. **Live Pipeline & E2E Flow Auditor** — 0 BLOCKER, 5 HIGH, 11 MEDIUM, 7 LOW.
  4. **Adversarial Edge-Case & Wildcard Auditor** — 0 BLOCKER, 4 HIGH, 6 MEDIUM, 3 LOW.
- [x] Все дедуплицированные находки разложены по **2 финальным этапам: 7.9 и 7.10**.

#### Этап 7.9 — Deep Audit Hardening (1/2): Безопасность, 1 GB VPS, Математика, БД и Telegram-бот — Готово ✅
- [x] **Безопасность, NATS-устойчивость и 1 GB VPS (`Caddyfile`, `app/workers/nats_ingestor.py`, `app/infra/{dumps_fetcher,aodp_rest_client}.py`, `app/schemas/math.py`, `app/services/math_service.py`, `app/web/static/dashboard.js`):**
  - **`Caddyfile` разделение `max_size` (HIGH):** разнесены `@ingest` (`/*/*.ingest` → `5MiB`), `@auth` (`/api/v1/auth/*` → `16KiB`) и `@web` (`256KiB`), закрыв OOM DoS на публичный `/api/v1/auth/login` до rate limiter.
  - **`NatsIngestorWorker` backoff (HIGH):** добавлен монотонный backoff `_order_retry_after` (`2s → 4s → 8s → 15s`, сброс при успехе) против retry-шторма при сбое PostgreSQL + возврат неудавшегося `_history_buffer` с капом (`500`) и backoff.
  - **Стриминг `items.json` (MEDIUM):** `DumpsFetcher.fetch_items_json()` переведён на `SpooledTemporaryFile` + `json.load(..., object_hook=...)` с отбросом `LocalizedDescriptions` и всех локалей кроме `EN-US`/`RU-RU`.
  - **Частичный успех AODP-чанков и `OverflowError` (MEDIUM + LOW):** при ошибке на чанке `k > 0` (`AodpPartialFetchError`) сохраняются уже скачанные чанки в `aodp_price_snapshots`, cooldown ставится только на успешные `item_id`, в `RefreshAodpResponse` возвращаются `partial_failure` + `warning` (выводятся в тост `dashboard.js`); `_parse_aodp_datetime` ловит `OverflowError`.
- [x] **Математика, Объёмы продаж и API-контракты (`app/core/math_engine/{economics,cooking,enchanting}.py`, `app/repositories/market_repo.py`, `app/services/math_service.py`, `app/api/math.py`):**
  - **Outlier-фильтр buy-спайков (HIGH):** в `economics.py` (а) при `sell_ref is None` и `>= 3` городах используется медиана `ref_buy` (для `< 3` — `max_buy`), (б) при `< 3` городах с инверсией плотный здоровый локальный стакан (`buy <= local_sell <= 1.35 * buy`) защищён от `max_buy` другого города; `_ensure_utc()` применяется в `max`, `classify_bm_freshness` и tie-breaker'ах `.timestamp()`.
  - **Cooking валидация, T1–T2 `station_fee` и филе/тролль-цены (HIGH + MEDIUM):** строгая валидация `tiers` (`1 <= t <= 8`, иначе `422`); `station_fee = 0` для T1–T2 еды; outlier-фильтр и реальный `location_name` для `T1_FISHCHOPS` direct sell; `manual_fillet_price > 0` для `"override"`; отсечка тролль-sell блюда при 2 городах (`> 2.5× min`).
  - **Enchant `.1 → .3`, слоты, `tier` vs `item_id`, `bm_fast_sell` и `use_my_buy_orders` (HIGH + MEDIUM):** добавлен переход `(1, 3)` (`souls + relics`); строгий префикс в `detect_enchant_slot()` с исключением мебели/маунтов/скинов/трофеев/токенов; `item_id.upper()` и `tier: int | None` (авто-вывод из `item_id` или `422` при конфликте); в `bm_fast_sell` `savings_vs_buying_target` считается от royal-city цены, `profit` — от BM buy; учтён `use_my_buy_orders` на базовой `.0` вещи.
  - **Объёмы продаж `timescale == 2` fallback (MEDIUM):** в `MarketRepository.get_daily_volumes_batch()` добавлен отдельный fallback по `timescale == 2` для пар без `timescale == 1` (без смешивания) и деление на реальный span дней `max(1, min(days, span_days))`.
- [x] **Telegram-бот и Back-to-Top-1 (`app/workers/tg/handlers/{market,orders}.py`, `app/workers/tg/{callbacks,fsm,keyboards}.py`, `app/workers/tg_notifier.py`, `app/core/tg_formatting.py`, `app/repositories/market_repo.py`):**
  - **Поиск `/ench` (HIGH + MEDIUM):** `search_items(..., limit=50, base_only=True, min_tier=4)` + inline-кнопки `EnchCB` при `> 1` совпадении.
  - **Защита `/ignored` от двойного клика (HIGH):** sha256 `key` в `IgnoredCB` с корректным отличием «Список устарел» (`raw_candidates is None`) от «Уже убрано из ЧС».
  - **Debounce-порядок в `TgNotifierService` (MEDIUM):** хранится `(my_price, outbid_count, detected_at, raw)` в `_pending_events` (сравнение по `outbid_count` в рамках одной цены и по `detected_at` при смене `my_price`).
  - **Единый `parse_silver_input` и форматирование `/food` (MEDIUM + LOW):** единая реализация в `app/core/tg_formatting.py` (`<= 19` цифр, ASCII) с реэкспортом в `app/workers/tg/fsm.py`; форматирование цены филе и явная подпись `профит батча`.
  - **Back-to-top-1 на SELL при исчезновении конкурента высшего качества (MEDIUM):** при multi-quality скане (`len(qualities) >= 2`) на `offer` очищаются исчезнувшие конкуренты `quality >= min(qualities)`, с сохранением защиты single-quality скана.
- [x] **Security/CLI тесты и приёмка 7.9:** авто-проверка `app.routes` (`verify_csrf`, `get_current_user`) и расширенная XSS-проверка `dashboard.js` в `tests/unit/test_openapi_contracts.py`; чистый exit code 1 без traceback в `scripts/manage_users.py` + интеграционный тест жизненного цикла; `tests/integration/test_stage79_regressions.py` + unit-тесты; `ruff check` (с `S`), `ruff format --check` (128 файлов), `mypy app` (75 файлов, 0 ошибок), `docker compose --profile prod config --quiet` PASS, `pytest tests/unit -q` (`144 passed`), `pytest --cov=app` (**`233 passed`, 82% покрытие**), `Stage 7.9 Adversarial Code Reviewer` (**`VERDICT: APPROVE`**, все 2 `MEDIUM` и 2 `NIT` закрыты и перепроверены).

#### Этап 7.10 — Deep Audit Hardening (2/2): Web UI UX, «Живая ходка», Auth-мелочи, Ops и Cleanup — Готово ✅
- [x] **Web UI Race Conditions и «Живая ходка» (`app/web/static/dashboard.js`, `app/web/templates/capes.html`, `app/db/models/math.py`, `alembic/versions/dad8fb6546bd_stage710_craft_run_is_bought.py`, `app/repositories/math_repo.py`, `app/services/math_service.py`, `app/schemas/math.py`, `app/api/math.py`):**
  - **Защита от устаревших `fetch`-ответов (HIGH):** добавлен монотонный `reqSeq` в `loadCapes`, `loadCooking`, `loadEnchant`, `ench-item-search`, `ov-item-search` и `tierSwitchSeq` на `#ench-tier` (плюс проверка `input.value.trim().length >= 2` перед показом dropdown и фидбек «Ничего не найдено» при 0 совпадениях).
  - **Живые итоги, статус «Закуплено» и точный дрейф «Ходки» (HIGH + MEDIUM):**
    - В `get_craft_run()` пересчитываются живые `live_unit_cost`, `live_total_profit`, `remaining_shopping_cost` (по незакупленным и нераскрафченным строкам), `combined_planned_qty`, учитывается `cape_station_fee_per_100` (включая `enchant_faction` через `_resolve_run_cape_item_value`), а общие мутабельные стаканы BM (`_consume_live_run_profit`) исключают двойной счёт дубликатов и фабрикацию прибыли сверх реальной глубины стакана; при добавлении в ходку (`addToRun`) передаётся честная средняя чистая выручка `expected_unit_sell`.
    - Добавлено поле `is_bought` (`BOOLEAN NOT NULL DEFAULT FALSE`, обратимая миграция Alembic `dad8fb6546bd` на `craft_run_items`) и кнопка «Закуплено» (отдельно от «Скрафчено», при «Скрафчено» автоматически ставится `is_bought=True`), пояснение дрейфа при дублях одного плаща, тост ошибки при `loadRun(true)`, `change`-обработчик на `#capes-bm-tax`, обновление `loadRun(true)` после инлайн-правки цены на Capes, и опциональный чекбокс «Авто 10с» для таблицы плащей (с исключением чекбоксов/radio из паузы фокуса).
- [x] **UX вкладок Enchant & Cooking (`app/web/templates/{enchant,cooking}.html`, `app/web/static/dashboard.js`, `app/services/math_service.py`, `app/schemas/math.py`):**
  - **`/dashboard/enchant` (HIGH + MEDIUM + LOW):** карточки рун/душ/реликов выводят `source` (с бейджем `My BUY`) и `location_name`; добавлен блок `My Buy Orders` (`EnchantResponse.my_buy_orders`, Q1) для активных buy-ордеров команды; рендерится `.1 → .3` и `display_name_ru || display_name_en || item_id`; при смене тира `T6 → T7` пробует переключить префикс выбранного предмета (`T6_... → T7_...`) с защитой `tierSwitchSeq`; добавлена подсказка для `BM Fast-Sell`; ввод `0` + Enter в `#ench-base-price` сбрасывает цену без `422`, добавлен `change`.
  - **`/dashboard/cooking` (MEDIUM):** ввод `0` + Enter в `#fillet-manual` сбрасывает ручную цену без `422`; умное переключение пресета Focus RRR (`47.9 ↔ 24.8` для Карлеона / `15.2`); `change`-обработчики на числовых полях (`#cook-rrr`, `#cook-fce`, `#cook-station`, `#fillet-manual`).
- [x] **Auth UX, Cache-Control, Day-0 Ops и Cleanup (`app/web/static/dashboard.js`, `app/web/templates/base.html`, `app/api/math.py`, `app/core/config.py`, `.env.example`, `app/workers/{tg_notifier,order_watcher,nats_ingestor}.py`, `app/core/math_engine/{capes,__init__}.py`, `app/services/{ingest_service,order_watcher_service}.py`, `app/repositories/market_repo.py`, `app/workers/tg/handlers/orders.py`):**
  - **Надёжный Logout и мульти-вкладки (HIGH + MEDIUM + LOW):** `performLogout()` ретраит через `silentRefresh(true)` при `401 || 403` и показывает тост при ошибке без цикла редиректов; добавлена кнопка **«Выйти везде»** (`POST /api/v1/auth/logout-all`) в `base.html`; добавлен `withStorageLockFallback` при отсутствии `navigator.locks` (plain HTTP LAN) и 1 авто-ретрай на гонку `403 CSRF`; `initLoginPage()` проверяет `/api/v1/auth/me` при свежем `REFRESH_TS_KEY` перед `silentRefresh(true)`.
  - **`Cache-Control: no-store` на всех `/api/v1/math/*`** (LOW).
  - **Ops & Day-0 (MEDIUM + LOW):** дефолты TTL в `app/core/config.py` и `nats_ingestor.py` синхронизированы с `.env.example` (`24h / 3d / 14d / 30d / 14d`); добавлена `192.168.0.0/16` в дефолт `TRUSTED_PROXY_IPS`; `tg_notifier._run_main` не падает в traceback crash-loop при пустом токене; `OrderWatcherWorker` получил 30с `_heartbeat_loop` при проверке `-mmin -2`.
  - **Cleanup мёртвого кода (LOW):** удалены неиспользуемые `BaseCapeMethod`/`BaseCapeEval`/`evaluate_base_cape_chain`/`base_chain` (`capes.py`, `__init__.py`, `test_math_capes.py`), `cleanup_daily_retention` (`ingest_service.py`), `count_recent_orders` (`market_repo.py`), `list_client_heartbeats` (`order_watcher_service.py`), и переиспользован `_TRANSIENT_INPUT_KEYS` из `fsm.py` в `orders.py` (плюс фикс `data.get("ignored_candidates")` после чистого рестарта).
- [x] **Тесты и приёмка 7.10:**
  - Обратимость Alembic `dad8fb6546bd` (`upgrade head → downgrade -1 → upgrade head`) проверена строго на `albion_db_test`.
  - `tests/integration/test_stage710_regressions.py` + обновлённые unit-тесты; `ruff check` (с `S`), `ruff format --check` (129 файлов), `mypy app` (75 файлов, 0 ошибок), `docker compose --profile prod config --quiet` PASS, `pytest tests/unit -q` (`143 passed`), `pytest --cov=app` (**`235 passed`, 0 warnings, 82% покрытие**), `Stage 7.10 Adversarial Code Reviewer` (**`VERDICT: APPROVE`** после фикса `BLOCKER` на tiered BM ladder + 2 `HIGH` в `dashboard.js` + 2 `MEDIUM` + 1 `NIT`).
- [ ] **Финал после 7.10:** живая проверка на 2 окнах браузера + `albiondata-client.exe` + Telegram (`docker stats` под 896m) и мёрдж `dev → main`.
