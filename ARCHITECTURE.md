# Архитектура: Albion Market Platform

Модульная платформа на **Python 3.11+ (`asyncio`)** для 24/7 сбора рыночных данных **Albion Online** (один регион из `.env`, по умолчанию `europe`), последующей аналитики/математики и уведомлений о перебитии ордеров.

Разворачивается на одном VPS через `docker-compose`.

---

## 1. Контейнеры и потоки данных

```mermaid
flowchart TB
    subgraph External["Внешние источники"]
        AODP["Public AODP NATS\n(europe: 34222)"]
        CLIENT["Локальный albiondata-client\n-i https://domain/secret"]
        DUMPS["GitHub ao-bin-dumps\n(items.json, world.txt)"]
    end

    subgraph VPS["VPS (docker-compose.yml)"]
        CADDY["caddy\n(HTTPS reverse proxy, prod)"]
        API["api (FastAPI + Uvicorn)\n/health, /secret/*.ingest, /api/v1/*"]
        INGEST["ingestor (worker)\nAODP NATS + TTL cleanup"]
        BUS[("local-nats\n(внутренняя шина, ~15MB RAM)")]
        DB[("PostgreSQL 16\nalbion_db / albion_db_test")]
        WATCHER["watcher (worker)\nЭтап 4: outbid engine"]
        BOT["notifier (aiogram)\nЭтап 5: Telegram alerts"]
    end

    subgraph Future["Будущие модули"]
        MATH["app/core/math_engine/\n(перенос таблиц и скриптов)"]
    end

    AODP -->|"marketorders/histories/gold .deduped"| INGEST
    CLIENT -->|"HTTP POST JSON"| CADDY --> API
    DUMPS -.->|"CLI seed / sync"| DB

    INGEST -->|"batch UPSERT"| DB
    API -->|"UPSERT (source=my_client)"| DB
    INGEST -->|"publish albion.order.upserted"| BUS
    API -->|"publish albion.order.upserted"| BUS

    BUS -->|"subscribe"| WATCHER
    DB -.->|"cache load / state"| WATCHER
    WATCHER -->|"publish albion.alert.outbid"| BUS
    BUS -->|"subscribe"| BOT
    DB -.-> MATH
```

**Ключевой принцип:** `ingestor` (и ручки `ingest` в `api`) — единственные компоненты, знающие про протокол AODP. Всё остальное (алерты, будущая математика, веб-морда) работает исключительно с **PostgreSQL** и внутренним **локальным NATS**. Перезапуск бота или аналитики не прерывает сбор цен.

---

## 2. Внутренняя слоистость

Правила импортов автоматически контролируются AST-тестом `tests/unit/test_architecture_layers.py` (адаптировано из `DaniiilPA/deadlock_backend`).

```mermaid
flowchart LR
    API["app/api\n(FastAPI routers)"] --> SVC["app/services\n(use-cases)"]
    WRK["app/workers\n(ingestor, watcher, tg_bot)"] --> SVC
    WRK --> INFRA["app/infra\n(NATS, AODP, dumps)"]
    SVC --> REPO["app/repositories\n(SQLAlchemy queries)"]
    SVC --> CORE["app/core\n(pure domain & math)"]
    SVC --> INFRA
    REPO --> DBM["app/db/models\n(ORM models)"]
    API --> SCH["app/schemas\n(Pydantic v2 DTOs)"]
    SVC --> SCH
    WRK --> SCH
    INFRA --> SCH
```

- **`app/core/`** (включая зарезервированный `app/core/math_engine/`): чистая бизнес-логика, конфиг, исключения, нормализация цен, правила перебитий, будущая математика крафта/ЧР. **Ноль** зависимостей от БД, FastAPI, NATS, Telegram и HTTP.
- **`app/schemas/`**: строгие Pydantic v2 DTO для входящих пакетов AODP, событий шины и REST API. Без мутабельных дефолтов.
- **`app/repositories/`**: все SQL-запросы и `ON CONFLICT DO UPDATE` (upsert).
- **`app/infra/`**: клиенты внешнего мира — `aodp_nats_client`, локальный `EventBus` (`nats-py`), загрузчик `ao-bin-dumps`.
- **`app/services/`**: сценарии (use-cases), связывающие `core`, `repositories` и `infra` (через интерфейсы/`Protocol`).
- **`app/api/`**: тонкие FastAPI-роутеры без прямого SQL.
- **`app/workers/`**: долгоживущие фоновые процессы (`nats_ingestor`, `order_watcher`, `tg_notifier`).

---

## 3. Стек технологий

| Компонент | Технология | Обоснование |
| :--- | :--- | :--- |
| Язык | Python 3.11+ | Единый стек по всей монорепе; удобный перенос твоих скриптов и таблиц |
| API / HTTP Ingest | FastAPI + Uvicorn | Асинхронный приём батчей `-i`, `/health`, Read API, Swagger, `ASGITransport` в тестах |
| База данных | PostgreSQL 16 (`postgres:16-alpine`) | Быстрый `UPSERT`, составные и partial индексы, изоляция тестов через `SAVEPOINT` |
| ORM и миграции | SQLAlchemy 2.0 (`asyncio` + `asyncpg`) + Alembic | Надёжная типизированная работа с Postgres и обратимые миграции |
| Стриминг и шина | NATS (`nats:2-alpine`) + `nats-py` | Единый протокол для подписки на AODP и внутренней шины (~15 MB RAM) |
| Уведомления | `aiogram 3.x` *(Этап 5)* | Нативный `asyncio`, inline-кнопки |
| Валидация / конфиг | Pydantic v2 + `pydantic-settings` | Строгая валидация `.env`, пакетов AODP и событий шины |
| Качество кода | `ruff` (`check` + `format`), `mypy --strict`, `pytest`, `pytest-cov`, `freezegun` | Жёсткий Quality Gate на каждом шаге + read-only `code-reviewer` субагент |
| Деплой | Docker Compose + Caddy (профиль `prod`) | Один VPS за 3–6 $/мес, автоматический HTTPS для приватного `-i` |

---

## 4. Схема БД (PostgreSQL 16)

### `items` *(справочник из `ao-bin-dumps/formatted/items.json`)*
- `unique_name VARCHAR(128) PK` (напр., `T5_RELIC`, `T6_2H_BOW@2`)
- `albion_index INTEGER UNIQUE NULL` (индексирован) — числовой `Index` из `items.json`, нужен для резолва `AlbionId -> unique_name` в HTTP `markethistories.ingest`
- `name_en TEXT NULL`, `name_ru TEXT NULL`
- `tier SMALLINT NULL`, `enchant SMALLINT NULL`, `category VARCHAR(64) NULL`
- `updated_at TIMESTAMPTZ NOT NULL`

### `locations` *(справочник рынков/городов из `ao-bin-dumps/formatted/world.txt`)*
- `location_id VARCHAR(64) PK` — **строка**, чтобы не терять ведущие нули (напр., `"0007"` Thetford, `"3005"` Caerleon, `"3003"` Black Market) и вмещать длинные ID (макс. длина в `world.txt` — 38 символов, напр. `CrystalRealm-CrystalLeague-NonLethal`)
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
  - `ix_market_orders_book` на `(item_id, location_id, auction_type, quality, unit_price)`
  - `ix_market_orders_updated_at` на `(updated_at)` (для TTL-чистки)
  - `ix_market_orders_expires_at` на `(expires_at)` (для чистки истёкших ордеров)

### `market_histories` *(дневные/часовые объёмы и средние цены продаж)*
- PK: `(item_id, location_id, quality, timescale, bucket_timestamp)` — `timescale` (`0`=1h, `1`=24h, `2`=6h) предотвращает перезапись 1h и 6h бакетов из HTTP `-i` и AODP NATS
- `item_count INTEGER NOT NULL CHECK (item_count >= 0)`
- `avg_price BIGINT NOT NULL CHECK (avg_price >= 0)`
- `source VARCHAR(16) NOT NULL`
- `updated_at TIMESTAMPTZ NOT NULL`

### `gold_prices`
- `recorded_at TIMESTAMPTZ PK`
- `price INTEGER NOT NULL CHECK (price > 0)`

### `tracked_orders` *(Этап 4 — отслеживаемые собственные ордера)*
- `id UUID PK`
- `item_id VARCHAR(128) NOT NULL`
- `location_id VARCHAR(64) NOT NULL`
- `quality SMALLINT NOT NULL DEFAULT 1 CHECK (quality BETWEEN 1 AND 5)`
- `auction_type VARCHAR(16) NOT NULL CHECK (auction_type IN ('request', 'offer'))`
- `my_price BIGINT NOT NULL CHECK (my_price > 0)`
- `my_amount INTEGER NULL`
- `my_order_id BIGINT NULL` — точный ID твоего ордера (используется, чтобы не слать алерт на самого себя)
- `origin VARCHAR(16) NOT NULL DEFAULT 'manual'` (`'manual' | 'auto_sync'`)
- `status VARCHAR(16) NOT NULL DEFAULT 'active'` (`'active' | 'outbid' | 'paused' | 'done'`)
- `last_notified_price BIGINT NULL`
- `last_notified_at TIMESTAMPTZ NULL`
- `muted_until TIMESTAMPTZ NULL`
- `created_at TIMESTAMPTZ NOT NULL`, `updated_at TIMESTAMPTZ NOT NULL`

---

## 5. Контракты внутренней шины (локальный NATS)

| Subject | Издатель | Подписчики | Payload DTO |
| :--- | :--- | :--- | :--- |
| `albion.order.upserted` | `ingestor`, `api` | `watcher`, будущая `analytics` | `OrderUpsertedEvent` (`order_id`, `item_id`, `location_id`, `quality`, `auction_type`, `unit_price`, `amount`, `source`, `observed_at`) |
| `albion.history.upserted` | `ingestor`, `api` | будущая `analytics` | `HistoryUpsertedEvent` (`item_id`, `location_id`, `quality`, `bucket_timestamp`, `item_count`, `avg_price`) |
| `albion.tracked.changed` | `api`, `notifier` | `watcher` | `TrackedChangedEvent` (сигнал перечитать in-memory кэш `tracked_orders`) |
| `albion.alert.outbid` | `watcher` | `notifier` | `OutbidAlertEvent` (`tracked_order_id`, `item_id`, `location_id`, `auction_type`, `my_price`, `competitor_price`, `competitor_amount`, `competitor_order_id`, `diff`, `source`, `detected_at`) |

---

## 6. Правила определения перебитий и авто-синк своих ордеров

### Правило перебития (`app/core/outbid_rules.py`)
- **Любое** перебитие цены даже на **1 серебро** (`diff >= 1`).
- **Количество предметов у конкурента значения не имеет** — срабатывает на любой объём (`amount >= 1`).
- **Buy-ордер (`request`):** чужой `request` с `unit_price > my_price` (с учётом правил качества).
- **Sell-ордер (`offer`):** чужой `offer` с `unit_price < my_price` и `quality >= my_quality`.
- **Защита от самотриггера:** если известен `my_order_id`, входящее событие с `order_id == my_order_id` игнорируется.
- **Антиспам:** повторный алерт по той же цене конкурента подавляется; уведомление снова уходит, если конкурент сдвинул цену ещё дальше, либо после обновления `my_price`. Учитывается `muted_until`.

### Отслеживание «моих» ордеров
Штатный `ao-data/albiondata-client` **не** пересылает вкладку «Мои ордера», но в `client/operations.go` уже объявлены нужные Photon-операции:
- `opAuctionGetMyOpenRequests`
- `opAuctionGetMyOpenOffers`
- `opAuctionGetMyOpenAuctions`
- `opAuctionCreateRequest` / `opAuctionModifyAuction` / `opAuctionAbortRequest`

Поэтому архитектура поддерживает **два режима** через одну таблицу `tracked_orders`:
1. **Приватный эндпоинт `POST /<INGEST_SECRET>/myorders.ingest`:** принимает снапшот твоих активных ордеров (включая точные `Id`) из будущего небольшого форка `albiondata-client` (~50 строк Go, Этап 6).
2. **REST API / ручной fallback:** работает уже на Этапе 4–5, позволяет тестировать и пользоваться `order-watcher` ещё до написания форка клиента.

---

## 7. Будущая математика (`app/core/math_engine/`)

Пакет `app/core/math_engine/` намеренно оставлен пустым чистым модулем под защитой AST-тестов. Когда понадобятся расчёты (переработка/крафт 4.0–6.2, ЧР, дневные бонусы, логистика), существующие скрипты и таблицы переносятся туда в виде чистых функций с unit-тестами, а затем подключаются к `app/services/` и `app/api/` без переделки ядра сбора данных.
