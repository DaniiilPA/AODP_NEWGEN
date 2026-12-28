# Albion Market Platform

Модульная платформа на **Python 3.11+ (`asyncio`)** для 24/7 сбора рыночных данных **Albion Online** (публичный NATS AODP + приватные обновления с клиентов `albiondata-client -i`), командного отслеживания перебитий собственных ордеров в Telegram и расчёта профитности крафта (Web UI + Math Engine: **Плащи BM + Живая ходка**, **Еда и Рыбные соусы**, **Зачарование**).

Подробная архитектура: [ARCHITECTURE.md](ARCHITECTURE.md). Текущий прогресс: [PROGRESS.md](PROGRESS.md).

---

## Сервисы (`docker-compose.yml`)

7 постоянных prod-контейнеров укладываются ровно в **`896m`** суммарного `mem_limit` (под VPS **1 GB RAM / 10–15 GB SSD** с обязательным `1–2 GB swap`):

| Сервис | `mem_limit` | Назначение |
| :--- | :--- | :--- |
| `postgres` | `256m` | PostgreSQL 16 (хост-порт `127.0.0.1:5433`, внутри Docker `postgres:5432`, `max_connections=30`) |
| `nats` | `32m` | Локальная шина событий (`nats:2-alpine`) |
| `api` | `192m` | FastAPI: `/`, `/health`, `/{secret}/*.ingest`, `/login`, `/dashboard/*`, `/api/v1/auth/*`, `/api/v1/math/*` |
| `ingestor` | `128m` | 24/7 подписка на AODP NATS (`.deduped`) + TTL-чистка диска |
| `watcher` | `112m` | In-memory матчинг перебитий (`>= 1` серебро, учёт повторных `×N` и топ-5 конкурентов) |
| `notifier` | `128m` | Telegram-бот (`aiogram 3.x`) для личных чатов команды (`TELEGRAM_ALLOWED_CHAT_IDS`) |
| `caddy` *(profile `prod`)* | `48m` (`GOMEMLIMIT: 32MiB`) | HTTPS reverse proxy с HSTS/nosniff и редакцией секретов в логах |
| `migrate` *(one-shot)* | `256m` | Авто-применение `alembic upgrade head`, запуск `sync_catalog` и `manage_users` |

---

## Локальная разработка и тесты (Windows PowerShell)

```powershell
# 1. Виртуальное окружение и зависимости
python -m venv .venv
.\.venv\Scripts\pip.exe install -r requirements.txt -r requirements-dev.txt

# 2. Поднять Postgres + локальный NATS и создать тестовую БД (имя строго с суффиксом _test)
docker compose up -d postgres nats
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

## Деплой на VPS (Ubuntu / Docker Compose, 1 GB RAM / 10–15 GB SSD)

### 0. Swap 1–2 GB (обязательно для 1 GB RAM)
Нужен как страховка при `docker compose build`, `sync_catalog` и пиках памяти (`1G` на диске 10 GB SSD, `2G` если свободно ≥ 15 GB):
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
Обязательные переменные для прода (`ENV=prod`):
- `ENV=prod` *(отключает `/docs`, `/redoc`, `/openapi.json`, включает `Secure`-флаг на auth-cookies и запрещает дефолтные пароли/секреты)*
- `ALBION_DOMAIN=market.yourdomain.com` *(A-запись должна указывать на IP VPS)*
- `ALBION_SERVER=europe` *(или `west` / `east`)*
- `POSTGRES_PASSWORD=<сильный пароль>` *(только буквы/цифры, напр. `openssl rand -hex 24`, без `@:/#?%`; значение `postgrespassword` запрещено в `ENV=prod`)*
- `JWT_SECRET_KEY=<случайная строка ≥32 символа>` *(напр. `openssl rand -hex 32`; дефолтное значение **запрещено** в `ENV=prod`)*
- `TRUSTED_PROXY_IPS=127.0.0.1,::1,172.16.0.0/12` *(явный список IP/CIDR прокси, которым разрешено передавать `X-Forwarded-For`)*
- `INGEST_SECRET=<случайная строка 32+ символа>` *(необязательна, если задан `INGEST_SECRETS`)*
- `INGEST_SECRETS=daniil:<токен_1_32+>,friend:<токен_2_32+>` *(раздельные токены для 2 ПК; активность видна в `/status`)*
- `TELEGRAM_BOT_TOKEN=<токен от @BotFather>`
- `TELEGRAM_ALLOWED_CHAT_IDS=<chat_id_1>,<chat_id_2>` *(личные ID обоих игроков; узнать можно у `@userinfobot`)*

### 2. Запуск стека, справочника (включая рецепты `items.xml`) и создание аккаунтов Web UI
```bash
# Сборка и запуск всего стека (init-контейнер migrate сам накатит alembic upgrade head)
docker compose --profile prod up -d --build
docker builder prune -af

# Загрузить справочник items + locations + рецепты крафта из items.xml (через 256m профиль migrate)
docker compose run --rm --no-deps migrate python -m scripts.sync_catalog

# Создать аккаунты команды для Web UI (интерактивный ввод пароля без засветки в истории shell)
docker compose run --rm --no-deps migrate python -m scripts.manage_users create --username daniil --role admin
docker compose run --rm --no-deps migrate python -m scripts.manage_users create --username friend --role member

# Или неинтерактивно через stdin (не используйте аргумент --password — он отключён)
printf '%s\n' '<strong-password>' | docker compose run --rm --no-deps -T migrate python -m scripts.manage_users create --username daniil --role admin --password-stdin
```
Дополнительные команды CLI: `set-password --username <user>` (мгновенно отзывает все активные access и refresh токены через `token_version`), `deactivate`, `activate`, `list`.

### 3. Проверка периметра (`Caddyfile`) и вход в Web UI
Открытые наружу маршруты `Caddyfile`: `/`, `/health`, `/*/*.ingest`, `/login`, `/dashboard`, `/dashboard/*`, `/static/*`, `/api/v1/auth/*`, `/api/v1/math/*`. Всё остальное (`/docs`, `/openapi.json`, `/api/v1/market/*`, `/api/v1/tracked-orders/*`) возвращает **`404`**:
- `https://market.yourdomain.com/` → редирект `303` на `/dashboard/capes` (если не авторизован — на `/login`).
- `https://market.yourdomain.com/dashboard/capes` — **Плащи BM + Живая ходка** (14 фракций, `Q1+Q2`/`Q3+Q4`, свежесть `15м/45м`, дрейф BM, список закупки).
- `https://market.yourdomain.com/dashboard/cooking` — **Рыбные соусы + Еда** (`Chopped Fish` vs 16 рыб T1–T8, фокус/FCE, `T1_SEAWEED`, соусы RRR 0%, блюда с RRR).
- `https://market.yourdomain.com/dashboard/enchant` — **Зачарование** (`96/192/288/384`, `.0→.1`, `.0→.2`, `.1→.2`, `.2→.3`, `.0→.3`).
- `https://market.yourdomain.com/dashboard/overrides` — командные ручные цены (Tier 0, применяются к закупке компонентов).
- `curl https://market.yourdomain.com/health` → `{"status":"ok"}`
- `curl -i https://market.yourdomain.com/api/v1/market/stats` → **`404`**
- `curl -i https://market.yourdomain.com/docs` → **`404`**

### 4. Подключение 2 клиентов `albiondata-client`
На каждом ПК запускать клиент (наш форк `DaniiilPA/albiondata-client`) с личным токеном из `INGEST_SECRETS` (**без `/` в конце URL**):
```powershell
# ПК 1 (только на свой сервер)
albiondata-client.exe -i "https://market.yourdomain.com/<токен_1>"

# ПК 2 (или с дублированием в публичный AODP через запятую)
albiondata-client.exe -i "https://market.yourdomain.com/<токен_2>,https+pow://pow.europe.albion-online-data.com"
```

---

## Команды Telegram-бота

- **`/orders`** — обзор всех активных/перебитых ордеров по городам и меню управления (`[🔴 Перебитые (N)]`, `[📋 Все активные (N)]`, 5 королевских городов + доп. локации).
- **`/ignored`** — просмотр и удаление предметов из общего чёрного списка.
- **`/status`** — здоровье NATS/БД, ордеров за 5м/60м (`AODP NATS` vs `my_client`), heartbeats каждого ПК из `INGEST_SECRETS`, счётчики отслеживаемых ордеров.
- **`/book <предмет>`** — быстрый батч-срез `best_buy / best_sell / spread` по городам.
- **`/watch <предмет>`** — резервное ручное добавление ордера.
- **`/food [блюдо]`** — быстрый расчёт рыбных соусов (RRR 0%) и профита еды (Авалонский омлет 7.0–7.3 или выбранное блюдо с динамическим батчем `×N` и серебром/фокус).
- **`/ench <слот|предмет> [тир] [цена]`** — расчёт зачарования (`96/192/288/384`, `T4–T8`, поддержка цены с пробелами `135 000`, показ экономии и чистого профита после налога).
- **`/pause` / `/resume`** — личный тихий режим (только для твоего чата).

Кнопки под алертом перебития (мьют отключён): `[✅ Переставил +1 (...)]`, `[✏️ Своя цена]`, `[👌 Скрыть до нового перебития]`, `[❌ Не отслеживать]`, `[🗑 Завершить]`. При повторных перебитиях карточка **редактируется на месте** в обоих чатах (`Перебито уже N раз` + топ-5 ордеров конкурентов).

---

## Хранение данных (TTL) и логи

Значения задаются в `.env` (в `.env.example` настроены под диск **10–15 GB SSD**):
- `market_orders`: каждые 30 мин удаляются истёкшие и старше `ORDER_TTL_HOURS` (`24` ч).
- `market_histories`: раз в 6 ч удаляются старше `3` д (`timescale` 1h/6h) и `14` д (24h).
- `gold_prices`: раз в 6 ч удаляются старше `30` д.
- `tracked_orders` (`status='done'`): раз в 6 ч удаляются старше `14` д (`ignored` хранятся бессрочно).
- `aodp_price_snapshots`: раз в 6 ч удаляются старше `AODP_SNAPSHOT_TTL_DAYS` (`7` д).
- `refresh_tokens`: раз в 6 ч удаляются истёкшие/отозванные токены по окончании `expires_at` + `REFRESH_TOKEN_RETENTION_DAYS` (`7` д).
- Docker-логи ограничены `max-size: 5m`, `max-file: 2` на контейнер (≤ `70 MB` суммарно).
