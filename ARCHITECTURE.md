# Архитектура: Albion Market Platform

Модульная платформа на **Python 3.11+ (`asyncio`)** для 24/7 сбора рыночных данных **Albion Online** (один регион из `.env`, по умолчанию `europe`), командного отслеживания собственных ордеров с нескольких общих игровых аккаунтов и уведомлений о перебитии в личные Telegram-чаты.

Разворачивается на одном VPS через `docker-compose`.

---

## 1. Контейнеры и потоки данных

```mermaid
flowchart TB
    subgraph External["Внешние источники"]
        AODP["Public AODP NATS\n(europe: 34222)"]
        CLIENTS["2 ПК: albiondata-client -i\nhttps://domain/<token_1|token_2>"]
        DUMPS["GitHub ao-bin-dumps\n(items.json, world.txt)"]
    end

    subgraph VPS["VPS (docker-compose.yml)"]
        CADDY["caddy (prod)\nтолько /*.ingest и /health;\n/api/v1/* и /docs -> 404"]
        API["api (FastAPI + Uvicorn)\n/health, /<secret>/*.ingest, /api/v1/*"]
        INGEST["ingestor (worker)\nAODP NATS + TTL cleanup"]
        BUS[("local-nats\n(внутренняя шина, ~15MB RAM)")]
        DB[("PostgreSQL 16\nalbion_db / albion_db_test")]
        WATCHER["watcher (worker)\noutbid engine + competitor summary"]
        BOT["notifier (aiogram 3.x)\nрассылка на TELEGRAM_ALLOWED_CHAT_IDS"]
    end

    subgraph Future["Резерв"]
        MATH["app/core/math_engine/\n(чистая граница под будущую математику)"]
    end

    AODP -->|"marketorders/histories/gold .deduped"| INGEST
    CLIENTS -->|"HTTP POST JSON"| CADDY --> API
    DUMPS -.->|"CLI seed / sync"| DB

    INGEST -->|"batch UPSERT"| DB
    API -->|"UPSERT (source=my_client)"| DB
    INGEST -->|"publish albion.order.upserted"| BUS
    API -->|"publish albion.order.upserted"| BUS

    BUS -->|"subscribe"| WATCHER
    DB -.->|"cache + market_orders top-5"| WATCHER
    WATCHER -->|"albion.alert.outbid"| BUS
    API -->|"albion.tracked.resolved"| BUS
    BOT -->|"albion.tracked.resolved"| BUS
    BUS -->|"subscribe"| BOT
    DB -.-> MATH
```

**Ключевые принципы:**
- `ingestor` (и ручки `ingest` в `api`) — единственные компоненты, знающие про протокол AODP. Остальные сервисы работают исключительно с **PostgreSQL** и внутренним **локальным NATS**. Перезапуск бота не прерывает сбор цен.
- **Командная модель (ты + друг, 2 ПК, много общих/разных аккаунтов):** оба клиента льют рыночные цены в общую `market_orders` и «Мои ордера» в общий `myorders.ingest` через список именованных/раздельных токенов `INGEST_SECRETS` (с fallback на `INGEST_SECRET`). Все аккаунты общие — алерты уходят в **каждый** личный чат из `TELEGRAM_ALLOWED_CHAT_IDS`.

---

## 2. Внутренняя слоистость

Правила импортов автоматически контролируются AST-тестом `tests/unit/test_architecture_layers.py` (адаптировано из `DaniiilPA/deadlock_backend`).

```mermaid
flowchart LR
    API["app/api\n(FastAPI routers)"] --> SVC["app/services\n(use-cases)"]
    WRK["app/workers\n(ingestor, watcher, tg/)"] --> SVC
    WRK --> INFRA["app/infra\n(NATS, AODP, dumps)"]
    SVC --> REPO["app/repositories\n(SQLAlchemy queries)"]
    SVC --> CORE["app/core\n(pure domain & formatting)"]
    SVC --> INFRA
    REPO --> DBM["app/db/models\n(ORM models)"]
    API --> SCH["app/schemas\n(Pydantic v2 DTOs)"]
    SVC --> SCH
    WRK --> SCH
    INFRA --> SCH
```

- **`app/core/`**: чистая бизнес-логика, конфиг, исключения, нормализация цен, правила перебитий, форматирование карточек Telegram (`app/core/tg_formatting.py`), зарезервированный `app/core/math_engine/`. **Ноль** зависимостей от БД, FastAPI, NATS, Telegram и HTTP.
- **`app/schemas/`**: строгие Pydantic v2 DTO для входящих пакетов AODP, событий шины и REST API. Без мутабельных дефолтов.
- **`app/repositories/`**: все SQL-запросы и `ON CONFLICT DO UPDATE` (upsert).
- **`app/infra/`**: клиенты внешнего мира — `aodp_nats_client`, локальный `EventBus` (`nats-py`), загрузчик `ao-bin-dumps`.
- **`app/services/`**: сценарии (use-cases), связывающие `core`, `repositories` и `infra` (через интерфейсы/`Protocol`).
- **`app/api/`**: тонкие FastAPI-роутеры без прямого SQL.
- **`app/workers/`**: долгоживущие фоновые процессы (`nats_ingestor`, `order_watcher`, `tg_notifier` + пакет `app/workers/tg/` для роутеров/middleware/очереди отправки `aiogram`).

---

## 3. Стек технологий

| Компонент | Технология | Обоснование |
| :--- | :--- | :--- |
| Язык | Python 3.11+ | Единый стек по всей монорепе |
| API / HTTP Ingest | FastAPI + Uvicorn | Асинхронный приём батчей `-i`, `/health`, Read API, `ASGITransport` в тестах |
| База данных | PostgreSQL 16 (`postgres:16-alpine`) | Быстрый `UPSERT`, составные и partial индексы, изоляция тестов через `SAVEPOINT` |
| ORM и миграции | SQLAlchemy 2.0 (`asyncio` + `asyncpg`) + Alembic | Типизированная работа с Postgres и обратимые миграции |
| Стриминг и шина | NATS (`nats:2-alpine`) + `nats-py` | Единый протокол для подписки на AODP и внутренней шины (~15 MB RAM) |
| Уведомления | `aiogram 3.x` *(Этап 5)* | Нативный `asyncio`, редактирование карточек, inline-кнопки |
| Валидация / конфиг | Pydantic v2 + `pydantic-settings` | Строгая валидация `.env`, пакетов AODP и событий шины |
| Качество кода | `ruff` (`check` + `format`), `mypy --strict`, `pytest`, `pytest-cov`, `freezegun` | Жёсткий Quality Gate на каждом шаге + read-only `code-reviewer` субагент |
| Деплой | Docker Compose + Caddy (профиль `prod`) | Один VPS за 3–6 $/мес, автоматический HTTPS, ротация логов |

---

## 4. Схема БД (PostgreSQL 16)

### `items` *(справочник из `ao-bin-dumps/formatted/items.json`)*
- `unique_name VARCHAR(128) PK` (напр., `T5_RELIC`, `T6_2H_BOW@2`)
- `albion_index INTEGER UNIQUE NULL` (индексирован) — числовой `Index` из `items.json`, нужен для резолва `AlbionId -> unique_name` в HTTP `markethistories.ingest`
- `name_en TEXT NULL`, `name_ru TEXT NULL`
- `tier SMALLINT NULL`, `enchant SMALLINT NULL`, `category VARCHAR(64) NULL`
- `updated_at TIMESTAMPTZ NOT NULL`

### `locations` *(справочник рынков/городов из `ao-bin-dumps/formatted/world.txt`)*
- `location_id VARCHAR(64) PK` — **строка**, чтобы не терять ведущие нули (напр., `"0007"` Thetford, `"3005"` Caerleon, `"3003"` Black Market) и вмещать длинные ID (макс. длина в `world.txt` — 38 символов)
- `name VARCHAR(128) NOT NULL` *(индексирован, без `UNIQUE` — в `world.txt` встречаются дубликаты имён)*
- `is_black_market BOOLEAN NOT NULL DEFAULT FALSE`

### `market_orders` *(актуальный срез стакана)*
- `order_id BIGINT PK`
- `item_id VARCHAR(128) NOT NULL` — **без жёсткого FK** на `items`, чтобы новые предметы после патчей Albion не роняли ингест
- `location_id VARCHAR(64) NOT NULL`
- `quality SMALLINT NOT NULL CHECK (quality BETWEEN 1 AND 5)`
- `auction_type VARCHAR(16) NOT NULL CHECK (auction_type IN ('request', 'offer'))`
- `unit_price BIGINT NOT NULL CHECK (unit_price > 0)` — нормализованная цена в целом серебре
- `amount INTEGER NOT NULL CHECK (amount > 0)`
- `expires_at TIMESTAMPTZ NOT NULL`
- `source VARCHAR(16) NOT NULL CHECK (source IN ('aodp_nats', 'my_client'))`
- `updated_at TIMESTAMPTZ NOT NULL DEFAULT now()`
- Индексы:
  - `ix_market_orders_book` на `(item_id, location_id, auction_type, unit_price, quality)` (таблица настроена с `fillfactor=80` и более частым `autovacuum`)
  - `ix_market_orders_updated_at` на `(updated_at)` (для TTL-чистки)
  - `ix_market_orders_expires_at` на `(expires_at)` (для чистки истёкших ордеров)

### `market_histories` *(дневные/часовые объёмы и средние цены продаж)*
- PK: `(item_id, location_id, quality, timescale, bucket_timestamp)` — `timescale` (`0`=1h, `1`=24h, `2`=6h)
- `item_count INTEGER NOT NULL CHECK (item_count >= 0)`
- `avg_price BIGINT NOT NULL CHECK (avg_price >= 0)`
- `source VARCHAR(16) NOT NULL`
- `updated_at TIMESTAMPTZ NOT NULL`

### `gold_prices`
- `recorded_at TIMESTAMPTZ PK`
- `price INTEGER NOT NULL CHECK (price > 0)`

### `tracked_orders` *(общий командный пул отслеживаемых ордеров)*
- `id UUID PK`
- `item_id VARCHAR(128) NOT NULL`
- `location_id VARCHAR(64) NOT NULL`
- `quality SMALLINT NOT NULL DEFAULT 1 CHECK (quality BETWEEN 1 AND 5)`
- `auction_type VARCHAR(16) NOT NULL CHECK (auction_type IN ('request', 'offer'))`
- `my_price BIGINT NOT NULL CHECK (my_price > 0)`
- `my_amount INTEGER NULL`
- `my_order_id BIGINT NULL` — точный ID ордера (partial unique index `uq_tracked_orders_my_order_id`)
- `character_name VARCHAR(64) NULL` — имя персонажа, на котором стоит ордер (показывается в алерте и `/orders`, скоупит авто-синк)
- `origin VARCHAR(16) NOT NULL DEFAULT 'manual'` (`'manual' | 'auto_sync'`)
- `status VARCHAR(16) NOT NULL DEFAULT 'active'` (`'active' | 'outbid' | 'ignored' | 'paused' | 'done'`)
- `outbid_count INTEGER NOT NULL DEFAULT 0` — сколько уникальных перебитий произошло с последнего переставления
- `last_notified_price BIGINT NULL`
- `last_notified_at TIMESTAMPTZ NULL`
- `alert_dismissed BOOLEAN NOT NULL DEFAULT FALSE` — скрыта ли карточка кнопкой «Скрыть до нового перебития» (ордер остаётся `outbid` / `🟠` в `/orders`)
- `muted_until TIMESTAMPTZ NULL` *(не используется кнопками бота; поле остаётся для совместимости)*
- `created_at TIMESTAMPTZ NOT NULL`, `updated_at TIMESTAMPTZ NOT NULL`

### `tracked_order_competitors` *(Этап 4.5 — точный учёт повторных перебитий)*
- PK: `(tracked_order_id, competitor_order_id)`
- `tracked_order_id UUID NOT NULL FK -> tracked_orders(id) ON DELETE CASCADE`
- `competitor_order_id BIGINT NOT NULL`
- `unit_price BIGINT NOT NULL`
- `amount INTEGER NOT NULL`
- `first_seen_at TIMESTAMPTZ NOT NULL`, `last_seen_at TIMESTAMPTZ NOT NULL`
- Очищается, когда ордер переставляется (`my_price` изменился) или закрывается. Позволяет отличать нового конкурента (даже по той же цене!) от повторного пакета того же самого `order_id` из NATS.

### `tracked_order_alerts` *(Этап 4.5 — синхронизация карточек между чатами)*
- PK: `(tracked_order_id, chat_id)`
- `tracked_order_id UUID NOT NULL FK -> tracked_orders(id) ON DELETE CASCADE`
- `chat_id BIGINT NOT NULL`
- `message_id BIGINT NOT NULL`
- `updated_at TIMESTAMPTZ NOT NULL`
- Хранит `message_id` активной карточки в каждом чате из `TELEGRAM_ALLOWED_CHAT_IDS`, чтобы редактировать/удалять одно сообщение переживая рестарты контейнера.

### `ignored_items` *(Этап 4.5 — общий чёрный список предметов)*
- PK: `(item_id, location_id)`
- `item_id VARCHAR(128) NOT NULL`
- `location_id VARCHAR(64) NOT NULL DEFAULT ''` — пустая строка означает игнор предмета во всех городах
- `created_at TIMESTAMPTZ NOT NULL`

### `client_heartbeats` *(Этап 4.5 — активность клиентов `-i`)*
- `client_label VARCHAR(64) PK` — метка токена из `INGEST_SECRETS`
- `last_endpoint VARCHAR(64) NOT NULL`
- `last_seen_at TIMESTAMPTZ NOT NULL`
- `total_requests BIGINT NOT NULL DEFAULT 0`

### `tg_chat_settings` *(Этап 4.5 — личные настройки чата бота)*
- `chat_id BIGINT PK`
- `is_paused BOOLEAN NOT NULL DEFAULT FALSE`
- `updated_at TIMESTAMPTZ NOT NULL`

---

## 5. Контракты внутренней шины (локальный NATS)

| Subject | Издатель | Подписчики | Payload DTO |
| :--- | :--- | :--- | :--- |
| `albion.order.upserted` | `ingestor`, `api` | `watcher` | `OrderUpsertedEvent` (`order_id`, `item_id`, `location_id`, `quality`, `auction_type`, `unit_price`, `amount`, `source`, `observed_at`) |
| `albion.history.upserted` | `ingestor`, `api` | будущие модули | `HistoryUpsertedEvent` (`item_id`, `location_id`, `quality`, `timescale`, `bucket_timestamp`, `item_count`, `avg_price`) |
| `albion.tracked.changed` | `api`, `notifier` | `watcher` | `TrackedChangedEvent` (сигнал перечитать in-memory кэш `tracked_orders`) |
| `albion.alert.outbid` | `watcher` | `notifier` | `OutbidAlertEvent` (`tracked_order_id`, `item_id`, `location_id`, `quality`, `auction_type`, `character_name`, `my_price`, `competitor_price`, `competitor_amount`, `competitor_order_id`, `diff`, `outbid_count`, `total_competitors_count`, `total_competitors_amount`, `competitors: list[CompetingOrderSummary]` (топ-5), `source`, `detected_at`) |
| `albion.tracked.resolved` | `api`, `notifier` | `notifier` | `TrackedResolvedEvent` (`tracked_order_id`, `reason` (`'repriced' \| 'closed' \| 'ignored' \| 'deleted' \| 'competitor_gone' \| 'dismissed'`), `new_price: int \| None`, `resolved_at`) |

---

## 6. Правила перебитий, жизненный цикл алертов и авто-синк

### Детекция перебитий и повторные перебития (`×N`)
- **Триггер:** любое перебитие цены на **`>= 1` серебро**; количество предметов у конкурента значения не имеет (`amount >= 1`).
- **Качество:** Buy (`request`) — `competitor.quality <= tracked.quality`; Sell (`offer`) — `competitor.quality >= tracked.quality`.
- **Защита от самотриггера:** исключаются все известные `my_order_id` из общего пула `tracked_orders` (все ваши аккаунты — вы друг другу не перебиваете).
- **Повторные перебития (`tracked_order_competitors`):**
  - **1-е перебитие:** бот отправляет новую карточку во все личные чаты `TELEGRAM_ALLOWED_CHAT_IDS` (пуш) и сохраняет `(tracked_order_id, chat_id, message_id)` в `tracked_order_alerts`.
  - **2-е, 3-е, N-е перебитие** (новый чужой `competitor_order_id` выше твоей цены — даже по той же цене — либо изменение цены уже замеченного конкурента): `outbid_count += 1`, бот **редактирует то же сообщение** (`edit_message_text`) в обоих чатах, пишет `Перебито уже N раз` и показывает актуальный топ-5 ордеров выше твоей цены из `market_orders` (+ «и ещё K ордеров» и суммарное количество штук).
  - Повтор того же `competitor_order_id` с той же ценой из NATS тихо игнорируется и счётчик не увеличивает.

### Закрытие и удаление алертов
- **Автоматически:** при переставлении ордера в игре (`my_price` изменился в `myorders.ingest`) или исчезновении из полного снапшота по `(character_name, location_id, auction_type)` публикуется `albion.tracked.resolved`.
- **Вручную кнопками под карточкой** (кнопки мьюта **не** нужны):
  - `[✅ Переставил +1 (...)]` — обновляет `my_price` на `top ± 1`;
  - `[Своя цена]` — ввод числа;
  - `[❌ Не отслеживать]` — статус `ignored` (авто-синк обратно не включает);
  - `[🗑 Завершить]` — статус `done`.
- **Поведение карточки:** на `albion.tracked.resolved` бот **удаляет сообщение** во всех чатах из `tracked_order_alerts` (если сообщению > 48 ч или Telegram вернул `TelegramBadRequest` — фоллбэк `edit -> ✅ Закрыто` без кнопок). При переставлении `status = 'active'`, `outbid_count = 0`, записи `tracked_order_competitors` очищаются, бот снова ждёт первого перебития.

### Авто-синк «Моих ордеров» (`myorders.ingest`)
- В `ao-data/albiondata-client/client/operations.go` уже объявлены операции `opAuctionGetMyOpenRequests`, `opAuctionGetMyOpenOffers`, `opAuctionGetMyOpenAuctions`.
- На Этапе 6 отдельный мини-форк `albiondata-client` (~50 строк Go) шлёт `POST /<secret>/myorders.ingest` с полями `CharacterName`, `LocationId`, `AuctionType`, `IsFullSnapshot`, `Orders`.
- При `IsFullSnapshot=True` закрываются только `auto_sync`-ордера строго в рамках **`(character_name, location_id, auction_type)`** — включая случай **пустого** снапшота (`Orders: []`). Ручные (`origin='manual'`), `ignored`-ордера и предметы из `ignored_items` авто-синк никогда не перезатирает/не возвращает в отслежку.

---

## 7. Хранение данных (TTL) и защита VPS

### Политика чистки диска (в `nats_ingestor`)
- **`market_orders`:** каждые 30 мин удаляются ордера с `expires_at <= now` или `updated_at < now - ORDER_TTL_HOURS` (по умолчанию `48` часов).
- **`market_histories`:** раз в сутки — `14` дней для часовых/6ч бакетов (`timescale IN (0, 2)`) и `60` дней для суточных (`timescale = 1`).
- **`gold_prices`:** раз в сутки — `90` дней.
- **`tracked_orders` (`status = 'done'`):** раз в сутки — `30` дней (`ignored` хранятся бессрочно, чтобы авто-синк их не воскрешал).
- **Docker-логи:** ротация во всех сервисах `docker-compose.yml` (`max-size: "10m"`, `max-file: "3"`).

### Безопасность на VPS
- `Caddyfile` пускает в интернет **только** `/*.ingest` (и `/health`); `/api/v1/*` и `/docs` возвращают `404` снаружи.
- В `prod`-режиме FastAPI отключает Swagger (`/docs`, `/redoc`, `/openapi.json`).
- Несколько клиентских токенов (`INGEST_SECRETS` с метками ПК, напр. `pc1:<secret>,pc2:<secret>`, и fallback на одиночный `INGEST_SECRET`) проверяются через байтовый `hmac.compare_digest`. Статистика последнего пакета по каждой метке хранится для `/status`.
- Telegram middleware строго пропускает только `TELEGRAM_ALLOWED_CHAT_IDS`.

---

## 8. Резерв `app/core/math_engine/`

Пакет `app/core/math_engine/` оставлен чистой границей под защитой AST-тестов на случай будущих расширений. В текущий план работ (Этапы 4.5–6) не входит.
