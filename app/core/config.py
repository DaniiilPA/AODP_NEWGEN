"""Application settings loaded from environment variables.

This module lives in ``app/core/`` and intentionally avoids importing
FastAPI, SQLAlchemy, NATS, or any upper application layer.
"""

from typing import Literal

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

AlbionServer = Literal["europe", "west", "east"]
AppEnv = Literal["dev", "prod"]

DEFAULT_AODP_NATS_PORTS: dict[AlbionServer, int] = {
    "west": 4222,
    "east": 24222,
    "europe": 34222,
}


def _parse_ingest_secrets(raw: str) -> dict[str, str]:
    """Parse comma-separated ``label:secret`` or bare ``secret`` entries."""
    result: dict[str, str] = {}
    seen_secrets: set[str] = set()
    bare_index = 1
    for entry in raw.split(","):
        item = entry.strip()
        if not item:
            continue
        if ":" in item:
            label_part, secret_part = item.split(":", 1)
            label = label_part.strip()
            secret = secret_part.strip()
            if not label:
                raise ValueError("INGEST_SECRETS label must not be empty.")
        else:
            label = f"client_{bare_index}"
            bare_index += 1
            secret = item
        if len(label) > 64:
            raise ValueError(f"INGEST_SECRETS label '{label}' must be at most 64 characters.")
        if len(secret) < 16:
            raise ValueError(f"INGEST_SECRETS token for '{label}' must be at least 16 characters.")
        if label in result:
            raise ValueError(f"Duplicate label '{label}' in INGEST_SECRETS.")
        if secret in seen_secrets:
            raise ValueError(f"Duplicate secret token in INGEST_SECRETS for label '{label}'.")
        seen_secrets.add(secret)
        result[label] = secret
    return result


def _parse_chat_ids(raw: str) -> list[int]:
    """Parse comma-separated integer Telegram chat IDs preserving order."""
    ids: list[int] = []
    seen: set[int] = set()
    for entry in raw.split(","):
        item = entry.strip()
        if not item:
            continue
        try:
            chat_id = int(item)
        except ValueError as exc:
            raise ValueError(f"Invalid integer chat ID '{item}' in TELEGRAM_ALLOWED_CHAT_IDS.") from exc
        if chat_id not in seen:
            seen.add(chat_id)
            ids.append(chat_id)
    return ids


class Settings(BaseSettings):
    """Typed runtime configuration backed by ``.env`` and process env."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=True,
    )

    ENV: AppEnv = "dev"
    ALBION_SERVER: AlbionServer = "europe"
    AODP_NATS_URL: str = ""
    LOCAL_NATS_URL: str = "nats://nats:4222"

    DATABASE_URL: str = "postgresql+asyncpg://postgres:postgrespassword@postgres:5432/albion_db"
    TEST_DATABASE_URL: str = "postgresql+asyncpg://postgres:postgrespassword@localhost:5433/albion_db_test"

    INGEST_SECRET: str = Field(..., min_length=16)
    INGEST_SECRETS: str = ""
    INGEST_MAX_BODY_BYTES: int = Field(default=5 * 1024 * 1024, gt=0)

    ORDER_TTL_HOURS: int = Field(default=48, ge=1)
    COMPETITOR_FRESHNESS_MINUTES: int = Field(default=30, ge=1)
    MY_CLIENT_PRIORITY_MINUTES: int = Field(default=10, ge=1)
    HISTORY_TTL_DAYS_INTRADAY: int = Field(default=14, ge=1)
    HISTORY_TTL_DAYS_DAILY: int = Field(default=60, ge=1)
    GOLD_TTL_DAYS: int = Field(default=90, ge=1)
    DONE_ORDER_TTL_DAYS: int = Field(default=30, ge=1)

    TELEGRAM_BOT_TOKEN: str = ""
    TELEGRAM_ALLOWED_CHAT_ID: int | None = None
    TELEGRAM_ALLOWED_CHAT_IDS: str = ""

    LOG_LEVEL: str = "INFO"

    @model_validator(mode="after")
    def _validate_multi_values(self) -> "Settings":
        if self.INGEST_SECRETS.strip():
            _parse_ingest_secrets(self.INGEST_SECRETS)
        if self.TELEGRAM_ALLOWED_CHAT_IDS.strip():
            _parse_chat_ids(self.TELEGRAM_ALLOWED_CHAT_IDS)
        return self

    def resolved_aodp_nats_url(self) -> str:
        """Return explicit AODP NATS URL or derive it from ``ALBION_SERVER``."""
        if self.AODP_NATS_URL:
            return self.AODP_NATS_URL
        port = DEFAULT_AODP_NATS_PORTS[self.ALBION_SERVER]
        return f"nats://public:thenewalbiondata@nats.albion-online-data.com:{port}"

    def resolved_ingest_secrets(self) -> dict[str, str]:
        """Return labeled ingest tokens from ``INGEST_SECRETS`` or fallback ``INGEST_SECRET``."""
        if self.INGEST_SECRETS.strip():
            parsed = _parse_ingest_secrets(self.INGEST_SECRETS)
            if parsed:
                return parsed
        return {"default": self.INGEST_SECRET}

    def resolved_telegram_chat_ids(self) -> list[int]:
        """Return deduplicated allowed Telegram chat IDs preserving order."""
        ids = _parse_chat_ids(self.TELEGRAM_ALLOWED_CHAT_IDS) if self.TELEGRAM_ALLOWED_CHAT_IDS.strip() else []
        if self.TELEGRAM_ALLOWED_CHAT_ID is not None and self.TELEGRAM_ALLOWED_CHAT_ID not in ids:
            ids.append(self.TELEGRAM_ALLOWED_CHAT_ID)
        return ids


settings = Settings()
