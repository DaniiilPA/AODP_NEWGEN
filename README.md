# Albion Market Platform

Модульная платформа на **Python 3.11+ (`asyncio`)** для 24/7 сбора рыночных данных **Albion Online** (публичный NATS AODP + приватные обновления с клиентов `albiondata-client -i`), отслеживания перебитий собственных ордеров с общих аккаунтов и мгновенных уведомлений в личные чаты Telegram.

Подробная архитектура: [ARCHITECTURE.md](ARCHITECTURE.md). Текущий прогресс: [PROGRESS.md](PROGRESS.md).

---

## Сервисы (`docker-compose.yml`)

| Сервис | Назначение |
| :--- | :--- |
| `postgres` | PostgreSQL 16 (хост-порт `127.0.0.1:5433`, внутри Docker `postgres:5432`) |
| `nats` | Локальная шина событий (`nats:2-alpine`, ~15 MB RAM) |
| `api` | FastAPI: `/health`, приватные `/{secret}/*.ingest`, внутренний `/api/v1/*` |
| `ingestor` | 24/7 подписка на AODP NATS (`.deduped`) + TTL-чистка диска |
| `watcher` | In-memory матчинг перебитий (`>= 1` серебро, учёт повторных `×N` и топ-5 конкурентов) |
| `notifier` | Telegram-бот (`aiogram 3.x`) для личных чатов команды (`TELEGRAM_ALLOWED_CHAT_IDS`) |
| `caddy` *(profile `prod`)* | HTTPS reverse proxy: наружу **только** `/health` и `/*.ingest` (`/api/v1/*` и `/docs` -> `404`) |

---

## Локальная разработка и тесты (Windows PowerShell)

```powershell
# 1. Виртуальное окружение и зависимости
python -m venv .venv
.\.venv\Scripts\pip.exe install -r requirements.txt -r requirements-dev.txt

# 2. Поднять Postgres и создать тестовую БД (имя строго с суффиксом _test)
docker compose up -d postgres
docker compose exec postgres psql -U postgres -d albion_db -c "CREATE DATABASE albion_db_test;"

# 3. Применить миграции на тестовой БД
$env:ALEMBIC_DATABASE_URL = "postgresql+asyncpg://postgres:postgrespassword@localhost:5433/albion_db_test"
.\.venv\Scripts\alembic.exe upgrade head

# 4. Проверки качества (Quality Gate)
.\.venv\Scripts\ruff.exe check app tests scripts
.\.venv\Scripts\ruff.exe format --check app tests scripts
.\.venv\Scripts\mypy.exe app
.\.venv\Scripts\pytest.exe tests/unit -q
.\.venv\Scripts\pytest.exe --cov=app --cov-report=term-missing
```

---

## Деплой на VPS (Ubuntu / Docker Compose, профиль 1 GB RAM / 10–15 GB SSD)

Конфиги настроены под VPS **1 GB RAM / 10–15 GB SSD** (при обязательном `1 GB swap`): `notifier: 256m` (под `aiogram 3.x`), `postgres: 256m`, `migrate: 256m`, `api: 160m`, `ingestor: 144m`, `watcher: 128m`, `caddy: 64m`, `nats: 48m`; максимум соединений к БД — `14` (при `max_connections=30`), ориентир по диску с ОС, swap, Docker и БД — `~5–5.5 GB`.

### 0. Swap 1 GB (обязательно для 1 GB RAM)
Нужен как страховка при `docker compose build` и пиковых скачках памяти, не съедая лишнее место на 10 GB SSD:
```bash
sudo fallocate -l 1G /swapfile
sudo chmod 600 /swapfile
sudo mkswap /swapfile
sudo swapon /swapfile
echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab
```

### 1. Подготовка `.env`
```bash
cp .env.example .env
nano .env
```
Обязательные переменные для прода:
- `ENV=prod` *(отключает `/docs`, `/redoc`, `/openapi.json`)*
- `ALBION_DOMAIN=market.yourdomain.com` *(A-запись должна указывать на IP VPS)*
- `ALBION_SERVER=europe` *(или `west` / `east`)*
- `POSTGRES_PASSWORD=<сильный пароль>` *(только буквы/цифры, напр. `openssl rand -hex 24`, без `@:/#?%`; подставляется в `DATABASE_URL` в `docker-compose.yml`; значение `postgrespassword` запрещено в `ENV=prod`)*
- `INGEST_SECRET=<случайная строка 32+ символа>` *(необязательна, если задан `INGEST_SECRETS`)*
- `INGEST_SECRETS=daniil:<токен_1_32+>,friend:<токен_2_32+>` *(раздельные токены для 2 ПК; активность видна в `/status`)*
- `TELEGRAM_BOT_TOKEN=<токен от @BotFather>`
- `TELEGRAM_ALLOWED_CHAT_IDS=<chat_id_1>,<chat_id_2>` *(личные ID обоих игроков; узнать можно у `@userinfobot`)*

### 2. Запуск стека, авто-миграций и справочника предметов
```bash
docker compose --profile prod up -d --build
docker builder prune -af
docker compose run --rm --no-deps migrate python -m scripts.sync_catalog
```
*(Одноразовый init-контейнер `migrate` автоматически выполняет `alembic upgrade head` перед стартом `api` и воркеров. `sync_catalog` запускается через профиль `migrate` с лимитом `256m`, чтобы разбор 24 MB `items.json` не упёрся в `mem_limit` работающего `api`.)*
Проверка:
- `curl https://market.yourdomain.com/health` → `{"status":"ok"}`
- `curl -i https://market.yourdomain.com/api/v1/market/stats` → **`404`** (закрыто снаружи)
- `curl -i https://market.yourdomain.com/docs` → **`404`** (закрыто снаружи)

### 3. Подключение 2 клиентов `albiondata-client`
На каждом ПК запускать клиент с его личным токеном из `INGEST_SECRETS` (**без `/` в конце URL**):
```powershell
# ПК 1 (только на свой сервер)
albiondata-client.exe -i "https://market.yourdomain.com/<токен_1>"

# ПК 2 (или с дублированием в публичный AODP через запятую)
albiondata-client.exe -i "https://market.yourdomain.com/<токен_2>,https+pow://pow.europe.albion-online-data.com"
```

---

## Команды Telegram-бота

- **`/orders`** — обзор всех активных/перебитых ордеров, сгруппированный по городам (до 20 строк в превью), и меню управления: `[🔴 Перебитые (N)]`, `[📋 Все активные (N)]` (постранично) + 5 королевских городов (+ активные доп. локации) со счётчиками ордеров прямо на кнопках. Можно изменить цену, выкинуть ненужный ордер (`❌ Не отслеживать`), вернуть в отслежку или добавить предмет в общий чёрный список (`🚫 Игнорить в городе` / `🚫 Игнорить везде`).
- **`/ignored`** — просмотр и удаление предметов из общего чёрного списка.
- **`/status`** — здоровье NATS/БД, ордеров за 5м/60м, последнее время пакета по каждому ПК из `INGEST_SECRETS`, счётчики отслеживаемых ордеров.
- **`/book <предмет>`** — быстрый срез `best_buy / best_sell / spread` по королевским городам.
- **`/watch <предмет>`** — резервное ручное добавление ордера.
- **`/pause` / `/resume`** — личный тихий режим (действует только на твой чат, не мешая другу).

Кнопки под алертом перебития (мьют отключён): `[✅ Переставил +1 (...)]`, `[✏️ Своя цена]`, `[👌 Скрыть до нового перебития]`, `[❌ Не отслеживать]`, `[🗑 Завершить]`. При повторных перебитиях карточка **редактируется на месте** в обоих чатах (`Перебито уже N раз` + топ-5 ордеров конкурентов). Кнопка «Скрыть» удаляет карточку в обоих чатах, оставляя ордер с тихой пометкой `🟠` в `/orders`, и снова присылает алерт только при появлении **нового** конкурента лучше твоей цены. При закрытии или переставлении карточка **удаляется в обоих чатах** (для сообщений старше 48 часов — фоллбэк `✅ Закрыто`).

---

## Хранение данных (TTL) и логи

Значения ниже задаются в `.env` (по умолчанию в `.env.example` подобраны под диск **10–15 GB SSD**):
- `market_orders`: каждые 30 мин удаляются истёкшие и не обновлявшиеся > `ORDER_TTL_HOURS` (`24` ч).
- `market_histories`: раз в 6 ч удаляются старше `3` д (`timescale` 1h/6h) и `14` д (24h).
- `gold_prices`: раз в 6 ч удаляются старше `30` д.
- `tracked_orders` (`status='done'`): раз в 6 ч удаляются старше `14` д (`ignored` хранятся бессрочно).
- Docker-логи ограничены `max-size: 5m`, `max-file: 2` для каждого контейнера (≤ `70 MB` суммарно).
