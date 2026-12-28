"""Application settings loaded from environment variables.

This module lives in ``app/core/`` and intentionally avoids importing
FastAPI, SQLAlchemy, NATS, or any upper application layer.
"""

import ipaddress
from typing import Literal

from pydantic import Field, PrivateAttr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

AlbionServer = Literal["europe", "west", "east"]
AppEnv = Literal["dev", "prod"]
IpNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network

_PLACEHOLDER_INGEST_SECRET = "change-me-to-a-long-random-secret-at-least-32-chars"  # noqa: S105
_DEFAULT_DB_PASSWORD = "postgrespassword"  # noqa: S105
_DEFAULT_JWT_SECRET = "dev-insecure-jwt-secret-change-in-prod-at-least-32-chars"  # noqa: S105

DEFAULT_AODP_NATS_PORTS: dict[AlbionServer, int] = {
    "west": 4222,
    "east": 24222,
    "europe": 34222,
}

DEFAULT_AODP_REST_URLS: dict[AlbionServer, str] = {
    "west": "https://west.albion-online-data.com",
    "east": "https://east.albion-online-data.com",
    "europe": "https://europe.albion-online-data.com",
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


def _parse_trusted_proxy_networks(raw: str) -> tuple[IpNetwork, ...]:
    """Parse comma-separated IP addresses or CIDRs into immutable network objects."""
    networks: list[IpNetwork] = []
    seen: set[IpNetwork] = set()
    for entry in raw.split(","):
        item = entry.strip()
        if not item:
            continue
        try:
            net = ipaddress.ip_network(item, strict=False)
        except ValueError as exc:
            raise ValueError(f"Invalid IP or CIDR '{item}' in TRUSTED_PROXY_IPS.") from exc
        if net not in seen:
            seen.add(net)
            networks.append(net)
    return tuple(networks)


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
    AODP_REST_BASE_URL: str = ""
    LOCAL_NATS_URL: str = "nats://nats:4222"

    DATABASE_URL: str = "postgresql+asyncpg://postgres:postgrespassword@postgres:5432/albion_db"
    TEST_DATABASE_URL: str = "postgresql+asyncpg://postgres:postgrespassword@localhost:5433/albion_db_test"
    DB_POOL_SIZE: int = Field(default=5, ge=1)
    DB_MAX_OVERFLOW: int = Field(default=5, ge=0)
    DB_POOL_RECYCLE_SECONDS: int = Field(default=1800, ge=60)
    DB_STATEMENT_TIMEOUT_MS: int = Field(default=15000, ge=0)
    PUBLISH_HISTORY_EVENTS: bool = False

    INGEST_SECRET: str = ""
    INGEST_SECRETS: str = ""
    INGEST_MAX_BODY_BYTES: int = Field(default=5 * 1024 * 1024, gt=0)

    _cached_ingest_secrets: dict[str, str] | None = PrivateAttr(default=None)
    _cached_ingest_key: tuple[str, str] | None = PrivateAttr(default=None)
    _cached_trusted_proxies: tuple[IpNetwork, ...] | None = PrivateAttr(default=None)
    _cached_trusted_proxies_raw: str | None = PrivateAttr(default=None)

    ORDER_TTL_HOURS: int = Field(default=24, ge=1)
    COMPETITOR_FRESHNESS_MINUTES: int = Field(default=30, ge=1)
    MY_CLIENT_PRIORITY_MINUTES: int = Field(default=10, ge=1)
    HISTORY_TTL_DAYS_INTRADAY: int = Field(default=3, ge=1)
    HISTORY_TTL_DAYS_DAILY: int = Field(default=14, ge=1)
    GOLD_TTL_DAYS: int = Field(default=30, ge=1)
    DONE_ORDER_TTL_DAYS: int = Field(default=14, ge=1)
    AODP_SNAPSHOT_TTL_DAYS: int = Field(default=7, ge=1)
    REFRESH_TOKEN_RETENTION_DAYS: int = Field(default=7, ge=1)

    MATH_COMPONENT_STALE_HOURS: int = Field(default=24, ge=1)
    MATH_BM_FRESH_MINUTES: int = Field(default=15, ge=1)
    MATH_BM_WARN_MINUTES: int = Field(default=45, ge=1)
    AODP_FALLBACK_COOLDOWN_SECONDS: int = Field(default=300, ge=0)

    JWT_SECRET_KEY: str = _DEFAULT_JWT_SECRET
    ACCESS_TOKEN_EXPIRE_MINUTES: int = Field(default=15, ge=1, le=1440)
    REFRESH_TOKEN_EXPIRE_DAYS: int = Field(default=14, ge=1, le=90)
    AUTH_LOGIN_MAX_ATTEMPTS: int = Field(default=5, ge=1, le=100)
    AUTH_LOGIN_WINDOW_SECONDS: int = Field(default=900, ge=10, le=86400)
    TRUSTED_PROXY_IPS: str = "127.0.0.1,::1,172.16.0.0/12,192.168.0.0/16"

    TELEGRAM_BOT_TOKEN: str = ""
    TELEGRAM_ALLOWED_CHAT_ID: int | None = None
    TELEGRAM_ALLOWED_CHAT_IDS: str = ""

    LOG_LEVEL: str = "INFO"

    @field_validator("TELEGRAM_ALLOWED_CHAT_ID", mode="before")
    @classmethod
    def _empty_chat_id_to_none(cls, value: object) -> object:
        if value is None:
            return None
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @model_validator(mode="after")
    def _validate_multi_values(self) -> "Settings":
        resolved_secrets: dict[str, str]
        if self.INGEST_SECRETS.strip():
            resolved_secrets = _parse_ingest_secrets(self.INGEST_SECRETS)
            if not resolved_secrets:
                raise ValueError("INGEST_SECRETS must contain at least one valid token.")
        else:
            if len(self.INGEST_SECRET) < 16:
                raise ValueError("INGEST_SECRET must be at least 16 characters when INGEST_SECRETS is not set.")
            resolved_secrets = {"default": self.INGEST_SECRET}

        if len(self.JWT_SECRET_KEY.strip()) < 32:
            raise ValueError("JWT_SECRET_KEY must be at least 32 characters.")

        if self.ENV == "prod":
            for label, secret in resolved_secrets.items():
                if secret == _PLACEHOLDER_INGEST_SECRET:
                    raise ValueError(f"Placeholder INGEST_SECRET is forbidden in ENV=prod (label='{label}').")
            if f":{_DEFAULT_DB_PASSWORD}@" in self.DATABASE_URL:
                raise ValueError("Default DATABASE_URL password is forbidden in ENV=prod.")
            if self.JWT_SECRET_KEY == _DEFAULT_JWT_SECRET or self.JWT_SECRET_KEY.startswith("change-me"):
                raise ValueError("Default or placeholder JWT_SECRET_KEY is forbidden in ENV=prod.")

        self._cached_ingest_secrets = resolved_secrets
        self._cached_ingest_key = (self.INGEST_SECRETS, self.INGEST_SECRET)
        self._cached_trusted_proxies = _parse_trusted_proxy_networks(self.TRUSTED_PROXY_IPS)
        self._cached_trusted_proxies_raw = self.TRUSTED_PROXY_IPS
        if self.TELEGRAM_ALLOWED_CHAT_IDS.strip():
            _parse_chat_ids(self.TELEGRAM_ALLOWED_CHAT_IDS)
        if self.MATH_BM_WARN_MINUTES < self.MATH_BM_FRESH_MINUTES:
            raise ValueError("MATH_BM_WARN_MINUTES must be >= MATH_BM_FRESH_MINUTES.")
        return self

    def resolved_aodp_nats_url(self) -> str:
        """Return explicit AODP NATS URL or derive it from ``ALBION_SERVER``."""
        if self.AODP_NATS_URL:
            return self.AODP_NATS_URL
        port = DEFAULT_AODP_NATS_PORTS[self.ALBION_SERVER]
        return f"nats://public:thenewalbiondata@nats.albion-online-data.com:{port}"

    def resolved_aodp_rest_url(self) -> str:
        """Return explicit AODP REST base URL or derive it from ``ALBION_SERVER``."""
        if self.AODP_REST_BASE_URL.strip():
            return self.AODP_REST_BASE_URL.strip().rstrip("/")
        return DEFAULT_AODP_REST_URLS[self.ALBION_SERVER]

    def resolved_ingest_secrets(self) -> dict[str, str]:
        """Return cached labeled ingest tokens from ``INGEST_SECRETS`` or fallback ``INGEST_SECRET``."""
        key = (self.INGEST_SECRETS, self.INGEST_SECRET)
        if self._cached_ingest_secrets is None or self._cached_ingest_key != key:
            if self.INGEST_SECRETS.strip():
                self._cached_ingest_secrets = _parse_ingest_secrets(self.INGEST_SECRETS)
            else:
                self._cached_ingest_secrets = {"default": self.INGEST_SECRET}
            self._cached_ingest_key = key
        return dict(self._cached_ingest_secrets)

    def resolved_telegram_chat_ids(self) -> list[int]:
        """Return deduplicated allowed Telegram chat IDs preserving order."""
        ids = _parse_chat_ids(self.TELEGRAM_ALLOWED_CHAT_IDS) if self.TELEGRAM_ALLOWED_CHAT_IDS.strip() else []
        if self.TELEGRAM_ALLOWED_CHAT_ID is not None and self.TELEGRAM_ALLOWED_CHAT_ID not in ids:
            ids.append(self.TELEGRAM_ALLOWED_CHAT_ID)
        return ids

    def resolved_trusted_proxy_networks(self) -> tuple[IpNetwork, ...]:
        """Return cached parsed IP/CIDR networks from ``TRUSTED_PROXY_IPS``."""
        if self._cached_trusted_proxies is None or self._cached_trusted_proxies_raw != self.TRUSTED_PROXY_IPS:
            self._cached_trusted_proxies = _parse_trusted_proxy_networks(self.TRUSTED_PROXY_IPS)
            self._cached_trusted_proxies_raw = self.TRUSTED_PROXY_IPS
        return self._cached_trusted_proxies


settings = Settings()
