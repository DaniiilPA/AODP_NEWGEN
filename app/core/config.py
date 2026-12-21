"""Application settings loaded from environment variables.

This module lives in ``app/core/`` and intentionally avoids importing
FastAPI, SQLAlchemy, NATS, or any upper application layer.
"""

from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

AlbionServer = Literal["europe", "west", "east"]

DEFAULT_AODP_NATS_PORTS: dict[AlbionServer, int] = {
    "west": 4222,
    "east": 24222,
    "europe": 34222,
}


class Settings(BaseSettings):
    """Typed runtime configuration backed by ``.env`` and process env."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=True,
    )

    ALBION_SERVER: AlbionServer = "europe"
    AODP_NATS_URL: str = ""
    LOCAL_NATS_URL: str = "nats://nats:4222"

    DATABASE_URL: str = "postgresql+asyncpg://postgres:postgrespassword@postgres:5432/albion_db"
    TEST_DATABASE_URL: str = "postgresql+asyncpg://postgres:postgrespassword@localhost:5432/albion_db_test"

    INGEST_SECRET: str = Field(..., min_length=16)
    INGEST_MAX_BODY_BYTES: int = Field(default=5 * 1024 * 1024, gt=0)

    ORDER_TTL_HOURS: int = Field(default=48, ge=1)

    TELEGRAM_BOT_TOKEN: str = ""
    TELEGRAM_ALLOWED_CHAT_ID: int | None = None

    LOG_LEVEL: str = "INFO"

    def resolved_aodp_nats_url(self) -> str:
        """Return explicit AODP NATS URL or derive it from ``ALBION_SERVER``."""
        if self.AODP_NATS_URL:
            return self.AODP_NATS_URL
        port = DEFAULT_AODP_NATS_PORTS[self.ALBION_SERVER]
        return f"nats://public:thenewalbiondata@nats.albion-online-data.com:{port}"


settings = Settings()  # type: ignore[call-arg]
