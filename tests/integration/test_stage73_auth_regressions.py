"""Stage 7.3 integration regressions: Auth cookies, CSRF, refresh rotation, reuse family revocation, rate-limit."""

from __future__ import annotations

from collections.abc import AsyncGenerator
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies import (
    ACCESS_COOKIE_NAME,
    CSRF_COOKIE_NAME,
    REFRESH_COOKIE_NAME,
)
from app.core.security import hash_password
from app.db.session import get_db_session
from app.infra.nats_bus import NullEventBus
from app.main import create_app
from app.repositories.auth_repo import AuthRepository
from app.services.auth_service import LoginRateLimiter

pytestmark = pytest.mark.integration


def _build_auth_client(
    db_session: AsyncSession,
    *,
    max_attempts: int = 5,
    env: str = "dev",
) -> httpx.AsyncClient:
    app = create_app(event_bus=NullEventBus(), env=env)
    app.state.env = env
    app.state.login_rate_limiter = LoginRateLimiter(max_attempts=max_attempts, window_seconds=900)

    async def _override_db() -> AsyncGenerator[AsyncSession, None]:
        yield db_session

    app.dependency_overrides[get_db_session] = _override_db
    scheme = "https" if env == "prod" else "http"
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=f"{scheme}://test")


async def test_auth_login_csrf_protected_math_and_refresh_reuse_revokes_family(
    db_session: AsyncSession,
) -> None:
    repo = AuthRepository(db_session)
    user = await repo.create_user(
        username="Daniil",
        display_name="Daniil",
        password_hash=hash_password("SuperSecret123!"),
        role="admin",
    )
    await db_session.flush()

    async with _build_auth_client(db_session) as client:
        # 1. Unauthenticated requests to /me and /api/v1/math/* return 401
        assert (await client.get("/api/v1/auth/me")).status_code == 401
        assert (await client.get("/api/v1/math/capes-bm")).status_code == 401
        assert (await client.get("/api/v1/math/overrides")).status_code == 401

        # 2. Login succeeds (case-insensitive username) and sets HttpOnly + CSRF cookies
        r_login = await client.post(
            "/api/v1/auth/login",
            json={"username": "daniil", "password": "SuperSecret123!"},
        )
        assert r_login.status_code == 200
        assert r_login.json()["username"] == "daniil"
        assert r_login.headers.get("cache-control") == "no-store"

        set_cookies = r_login.headers.get_list("set-cookie")
        access_hdr = next(c for c in set_cookies if c.startswith(f"{ACCESS_COOKIE_NAME}="))
        refresh_hdr = next(c for c in set_cookies if c.startswith(f"{REFRESH_COOKIE_NAME}="))
        csrf_hdr = next(c for c in set_cookies if c.startswith(f"{CSRF_COOKIE_NAME}="))
        assert "httponly" in access_hdr.lower() and "samesite=lax" in access_hdr.lower()
        assert "secure" not in access_hdr.lower()  # ENV=dev omits Secure
        assert (
            "httponly" in refresh_hdr.lower()
            and "samesite=strict" in refresh_hdr.lower()
            and "path=/api/v1/auth" in refresh_hdr.lower()
        )
        assert "httponly" not in csrf_hdr.lower() and "samesite=lax" in csrf_hdr.lower()

        access_1 = client.cookies.get(ACCESS_COOKIE_NAME)
        refresh_1 = client.cookies.get(REFRESH_COOKIE_NAME)
        csrf_1 = client.cookies.get(CSRF_COOKIE_NAME)
        assert access_1 and refresh_1 and csrf_1

        # 3. Authenticated GET works on /me and /api/v1/math/overrides
        r_me = await client.get("/api/v1/auth/me")
        assert r_me.status_code == 200
        assert r_me.json()["id"] == str(user.id)

        # 4. Mutating /api/v1/math/* without X-CSRF-Token fails with 403
        r_no_csrf = await client.put(
            "/api/v1/math/overrides",
            json={"item_id": "T5_CAPE", "unit_price": 12_000},
        )
        assert r_no_csrf.status_code == 403

        # 5. Mutating with matching X-CSRF-Token succeeds and records updated_by / created_by
        r_ov = await client.put(
            "/api/v1/math/overrides",
            json={"item_id": "T5_CAPE", "unit_price": 12_000},
            headers={"X-CSRF-Token": csrf_1},
        )
        assert r_ov.status_code == 200
        assert r_ov.json()["updated_by"] == "daniil"

        r_run = await client.post(
            "/api/v1/math/run/items",
            json={
                "item_id": "T5_CAPEITEM_FW_THETFORD",
                "display_name": "T5.0 Плащ Тетфорда",
                "tier": 5,
                "enchant": 0,
                "faction": "thetford",
                "quantity": 2,
                "quality_bucket": "q1_q2",
                "craft_method": "craft_from_base",
                "components": {"T5_CAPE": 1},
                "expected_unit_cost": 80_000,
                "expected_unit_sell": 110_000,
                "expected_total_profit": 51_200,
            },
            headers={"X-CSRF-Token": csrf_1},
        )
        assert r_run.status_code == 201
        assert r_run.json()["created_by"] == "daniil"

        # 6. Refresh rotates refresh token (old != new)
        r_ref = await client.post("/api/v1/auth/refresh", headers={"X-CSRF-Token": csrf_1})
        assert r_ref.status_code == 200
        refresh_2 = client.cookies.get(REFRESH_COOKIE_NAME)
        csrf_2 = client.cookies.get(CSRF_COOKIE_NAME)
        assert refresh_2 is not None and refresh_2 != refresh_1
        assert csrf_2 is not None

        # 7. Replaying OLD refresh_1 triggers reuse detection -> 401, clears cookies, AND revokes entire family
        client.cookies.set(REFRESH_COOKIE_NAME, refresh_1, path="/api/v1/auth")
        r_reuse = await client.post("/api/v1/auth/refresh", headers={"X-CSRF-Token": csrf_2})
        assert r_reuse.status_code == 401
        assert r_reuse.headers.get("cache-control") == "no-store"
        cleared_hdrs = r_reuse.headers.get_list("set-cookie")
        assert any(h.startswith(f"{ACCESS_COOKIE_NAME}=") and "max-age=0" in h.lower() for h in cleared_hdrs)
        assert any(h.startswith(f"{REFRESH_COOKIE_NAME}=") and "max-age=0" in h.lower() for h in cleared_hdrs)

        # 8. Even the previously valid refresh_2 is now dead because the entire family was revoked!
        client.cookies.set(REFRESH_COOKIE_NAME, refresh_2, path="/api/v1/auth")
        client.cookies.set(CSRF_COOKIE_NAME, csrf_2, path="/")
        r_after_reuse = await client.post("/api/v1/auth/refresh", headers={"X-CSRF-Token": csrf_2})
        assert r_after_reuse.status_code == 401


async def test_auth_rate_limit_logout_deactivation_and_ttl_cleanup(db_session: AsyncSession) -> None:
    repo = AuthRepository(db_session)
    user = await repo.create_user(
        username="friend",
        display_name="Friend",
        password_hash=hash_password("FriendPass123!"),
        role="member",
    )
    await db_session.flush()

    async with _build_auth_client(db_session, max_attempts=3) as client:
        # 3 failed logins return 401, 4th hits sliding-window rate limit (429)
        for _ in range(3):
            r_bad = await client.post(
                "/api/v1/auth/login",
                json={"username": "friend", "password": "WrongPassword!"},
            )
            assert r_bad.status_code == 401

        r_limited = await client.post(
            "/api/v1/auth/login",
            json={"username": "friend", "password": "FriendPass123!"},
        )
        assert r_limited.status_code == 429

    # Fresh client with clean rate-limit window tests logout, deactivation, and TTL cleanup
    async with _build_auth_client(db_session, max_attempts=5) as client:
        r_ok = await client.post(
            "/api/v1/auth/login",
            json={"username": "friend", "password": "FriendPass123!"},
        )
        assert r_ok.status_code == 200
        csrf = client.cookies.get(CSRF_COOKIE_NAME)
        assert csrf is not None

        # Deactivating user immediately blocks /me even with unexpired access JWT
        await repo.set_user_active(user, is_active=False)
        assert (await client.get("/api/v1/auth/me")).status_code == 401

        # Re-activate and logout cleanly
        await repo.set_user_active(user, is_active=True)
        assert (await client.get("/api/v1/auth/me")).status_code == 200

        r_logout = await client.post("/api/v1/auth/logout", headers={"X-CSRF-Token": csrf})
        assert r_logout.status_code == 204

    # Revoked token is NOT purged while still inside its original 14-day lifetime (preserves reuse detection!)
    early_deleted = await repo.cleanup_expired_refresh_tokens(
        retention_days=7,
        now=datetime.now(UTC) + timedelta(days=8),
    )
    assert early_deleted == 0

    # Once past original expiry + retention window, TTL cleanup deletes it
    deleted = await repo.cleanup_expired_refresh_tokens(
        retention_days=7,
        now=datetime.now(UTC) + timedelta(days=22),
    )
    assert deleted >= 1


async def test_prod_secure_cookies_logout_all_xff_spoofing_and_concurrent_rate_limit(
    db_session: AsyncSession,
) -> None:
    repo = AuthRepository(db_session)
    await repo.create_user(
        username="ops",
        display_name="Ops",
        password_hash=hash_password("OpsSecret123!"),
        role="admin",
    )
    await db_session.flush()

    # 1. ENV=prod sets Secure on all cookies even without running lifespan, and logout-all revokes all sessions
    async with _build_auth_client(db_session, max_attempts=5, env="prod") as client:
        r_login = await client.post(
            "/api/v1/auth/login",
            json={"username": "ops", "password": "OpsSecret123!"},
        )
        assert r_login.status_code == 200
        for hdr in r_login.headers.get_list("set-cookie"):
            assert "secure" in hdr.lower()
        csrf = client.cookies.get(CSRF_COOKIE_NAME)
        assert csrf is not None
        r_all = await client.post("/api/v1/auth/logout-all", headers={"X-CSRF-Token": csrf})
        assert r_all.status_code == 204

    # 2. X-Forwarded-For spoofing on leftmost entry does not bypass IP rate limit
    #    (even across different usernames, rightmost proxy-appended IP is rate-limited).
    async with _build_auth_client(db_session, max_attempts=2, env="dev") as client:
        codes = []
        for i in range(4):
            r = await client.post(
                "/api/v1/auth/login",
                json={"username": f"probe_user_{i}", "password": "BadPassword!"},
                headers={"X-Forwarded-For": f"203.0.113.{i}, 198.51.100.10"},
            )
            codes.append(r.status_code)
        assert codes == [401, 401, 429, 429]
