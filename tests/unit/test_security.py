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
        token_version=3,
        now=now,
    )
    claims = decode_access_token(token, secret_key=secret, now=now + timedelta(minutes=10))
    assert claims.user_id == user_id
    assert claims.username == "daniil"
    assert claims.role == "admin"
    assert claims.token_version == 3

    # Invalid token_version rejected
    bad_tv_token = create_access_token(
        user_id=user_id,
        username="daniil",
        role="admin",
        secret_key=secret,
        expire_minutes=15,
        token_version=0,
        now=now,
    )
    with pytest.raises(UnauthorizedError):
        decode_access_token(bad_tv_token, secret_key=secret, now=now)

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


def test_login_rate_limiter_scopes_strict_limit_per_ip_user_with_global_breaker_and_safe_eviction() -> None:
    from app.services.auth_service import LoginRateLimiter

    now = datetime(2026, 12, 28, 12, 0, tzinfo=UTC)
    limiter = LoginRateLimiter(max_attempts=2, window_seconds=900, max_keys=4)

    # Lock out (1.1.1.1, "daniil") and IP 1.1.1.1
    assert limiter.check_and_consume(client_ip="1.1.1.1", username="daniil", now=now) is True
    assert limiter.check_and_consume(client_ip="1.1.1.1", username="daniil", now=now) is True
    assert limiter.check_and_consume(client_ip="1.1.1.1", username="daniil", now=now) is False

    # Legitimate user "daniil" from a different IP MUST NOT be locked out (no remote DoS)
    assert limiter.check_and_consume(client_ip="2.2.2.2", username="daniil", now=now) is True
    # Successful login clears (2.2.2.2, "daniil") and refunds only its own attempt
    limiter.clear(client_ip="2.2.2.2", username="daniil")
    assert limiter.check_and_consume(client_ip="1.1.1.1", username="daniil", now=now) is False

    # Flood with 10 junk usernames + IPs to trigger max_keys eviction
    for i in range(10):
        limiter.check_and_consume(client_ip=f"9.9.9.{i}", username=f"junk_{i}", now=now + timedelta(seconds=i + 1))

    # Active lockout on (1.1.1.1, "daniil") MUST still be enforced after eviction!
    assert limiter.check_and_consume(client_ip="1.1.1.1", username="daniil", now=now + timedelta(seconds=20)) is False

    # Global per-username circuit breaker (>= 30 default) triggers against distributed brute force
    dist_limiter = LoginRateLimiter(max_attempts=5, window_seconds=900)
    for i in range(30):
        assert (
            dist_limiter.check_and_consume(
                client_ip=f"10.0.{i // 250}.{i % 250 + 1}",
                username="target",
                now=now,
            )
            is True
        )
    assert dist_limiter.check_and_consume(client_ip="198.51.100.77", username="target", now=now) is False


def test_settings_trusted_proxy_ips_and_client_ip_resolution(monkeypatch: pytest.MonkeyPatch) -> None:
    from starlette.requests import Request

    from app.api.auth import _client_ip
    from app.core.config import settings as global_settings

    s_ok = Settings(  # type: ignore[call-arg]
        _env_file=None,
        INGEST_SECRET="a" * 32,
        TRUSTED_PROXY_IPS="127.0.0.1, ::1, 172.16.0.0/12",
    )
    assert len(s_ok.resolved_trusted_proxy_networks()) == 3

    s_empty = Settings(_env_file=None, INGEST_SECRET="a" * 32, TRUSTED_PROXY_IPS="")  # type: ignore[call-arg]
    assert s_empty.resolved_trusted_proxy_networks() == ()

    with pytest.raises(PydanticValidationError):
        Settings(_env_file=None, INGEST_SECRET="a" * 32, TRUSTED_PROXY_IPS="not-a-cidr")  # type: ignore[call-arg]

    def _make_req(peer: str, xff_headers: list[str]) -> Request:
        scope = {
            "type": "http",
            "method": "POST",
            "path": "/api/v1/auth/login",
            "headers": [(b"x-forwarded-for", h.encode("latin-1")) for h in xff_headers],
            "client": (peer, 12345),
        }
        return Request(scope)

    monkeypatch.setattr(global_settings, "TRUSTED_PROXY_IPS", "127.0.0.1,172.16.0.0/12")
    # Multi-header XFF: walks right-to-left, skips trusted proxy 172.18.0.2, returns real client 198.51.100.42
    req_multi = _make_req("127.0.0.1", ["203.0.113.9", "198.51.100.42, 172.18.0.2"])
    assert _client_ip(req_multi) == "198.51.100.42"

    # Malformed IP in XFF falls back safely to peer
    req_bad = _make_req("127.0.0.1", ["198.51.100.42, evil-string"])
    assert _client_ip(req_bad) == "127.0.0.1"

    # Untrusted RFC1918 peer (10.0.0.5 not in TRUSTED_PROXY_IPS) ignores XFF completely
    req_untrusted = _make_req("10.0.0.5", ["198.51.100.42"])
    assert _client_ip(req_untrusted) == "10.0.0.5"

    # Stage 7.8: IPv4-mapped IPv6 addresses unwrap cleanly for both trusted proxies and clients
    req_mapped = _make_req("::ffff:127.0.0.1", ["::ffff:198.51.100.42, ::ffff:172.18.0.2"])
    assert _client_ip(req_mapped) == "198.51.100.42"
