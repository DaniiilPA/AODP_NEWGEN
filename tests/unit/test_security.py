import uuid
from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError as PydanticValidationError

from app.core.config import Settings
from app.core.exceptions import UnauthorizedError, ValidationError
from app.core.security import (
    create_access_token,
    decode_access_token,
    generate_csrf_token,
    generate_refresh_token,
    hash_password,
    hash_refresh_token,
    verify_csrf_tokens,
    verify_dummy_password,
    verify_password,
)


def test_scrypt_password_hashing_and_verification() -> None:
    pw_hash = hash_password("StrongPass123!")
    assert pw_hash.startswith("scrypt$n=16384,r=8,p=1$")
    assert verify_password("StrongPass123!", pw_hash) is True
    assert verify_password("WrongPass123!", pw_hash) is False
    assert verify_password("", pw_hash) is False
    assert verify_password("StrongPass123!", "invalid-format") is False
    assert verify_password("StrongPass123!", "scrypt$n=9999999,r=8,p=1$aa$bb") is False

    # Constant-time dummy check does not raise
    verify_dummy_password("anything")

    with pytest.raises(ValidationError):
        hash_password("short")
    with pytest.raises(ValidationError):
        hash_password("x" * 200)


def test_access_jwt_create_decode_and_expiration() -> None:
    secret = "s" * 48
    user_id = uuid.uuid4()
    now = datetime(2026, 12, 28, 12, 0, tzinfo=UTC)

    token = create_access_token(
        user_id=user_id,
        username="daniil",
        role="admin",
        secret_key=secret,
        expire_minutes=15,
        now=now,
    )
    claims = decode_access_token(token, secret_key=secret, now=now + timedelta(minutes=10))
    assert claims.user_id == user_id
    assert claims.username == "daniil"
    assert claims.role == "admin"

    # Expired token rejected
    with pytest.raises(UnauthorizedError):
        decode_access_token(token, secret_key=secret, now=now + timedelta(minutes=16))

    # Wrong signing secret rejected
    with pytest.raises(UnauthorizedError):
        decode_access_token(token, secret_key="x" * 48, now=now)

    # Empty / malformed token rejected
    with pytest.raises(UnauthorizedError):
        decode_access_token("", secret_key=secret, now=now)


def test_refresh_hash_and_csrf_tokens() -> None:
    raw = generate_refresh_token()
    digest = hash_refresh_token(raw)
    assert len(digest) == 64
    assert digest == hash_refresh_token(raw)
    assert digest != hash_refresh_token(generate_refresh_token())

    csrf = generate_csrf_token()
    assert verify_csrf_tokens(csrf, csrf) is True
    assert verify_csrf_tokens(csrf, "different") is False
    assert verify_csrf_tokens(csrf, None) is False
    assert verify_csrf_tokens("", "") is False


def test_settings_forbids_default_or_short_jwt_secret_in_prod() -> None:
    with pytest.raises(PydanticValidationError):
        Settings(  # type: ignore[call-arg]
            _env_file=None,
            ENV="prod",
            INGEST_SECRET="a" * 32,
            DATABASE_URL="postgresql+asyncpg://postgres:StrongDbPass123@postgres:5432/albion_db",
            # default JWT_SECRET_KEY must be rejected in prod
        )

    with pytest.raises(PydanticValidationError):
        Settings(  # type: ignore[call-arg]
            _env_file=None,
            ENV="dev",
            INGEST_SECRET="a" * 32,
            JWT_SECRET_KEY="too-short",
        )

    valid_prod = Settings(  # type: ignore[call-arg]
        _env_file=None,
        ENV="prod",
        INGEST_SECRET="a" * 32,
        DATABASE_URL="postgresql+asyncpg://postgres:StrongDbPass123@postgres:5432/albion_db",
        JWT_SECRET_KEY="z" * 48,
    )
    assert valid_prod.ENV == "prod"


def test_login_rate_limiter_eviction_never_clears_active_lockout() -> None:
    from app.services.auth_service import LoginRateLimiter

    now = datetime(2026, 12, 28, 12, 0, tzinfo=UTC)
    limiter = LoginRateLimiter(max_attempts=2, window_seconds=900, max_keys=4)

    # Lock out user "daniil"
    assert limiter.check_and_consume(client_ip="1.1.1.1", username="daniil", now=now) is True
    assert limiter.check_and_consume(client_ip="1.1.1.2", username="daniil", now=now) is True
    assert limiter.check_and_consume(client_ip="1.1.1.3", username="daniil", now=now) is False

    # Flood with 10 junk usernames + IPs to trigger max_keys eviction
    for i in range(10):
        limiter.check_and_consume(client_ip=f"2.2.2.{i}", username=f"junk_{i}", now=now + timedelta(seconds=i + 1))

    # Active lockout on "daniil" MUST still be enforced!
    assert limiter.check_and_consume(client_ip="3.3.3.3", username="daniil", now=now + timedelta(seconds=20)) is False
