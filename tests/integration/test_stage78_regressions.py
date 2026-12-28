"""Stage 7.8 integration regressions: auth TOCTOU & lock-ordered refresh, base_only/min_tier search, UI NITs."""

from __future__ import annotations

from collections.abc import AsyncGenerator
from pathlib import Path

import httpx
import pytest
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.catalog_parser import CatalogItemRecord
from app.core.exceptions import UnauthorizedError
from app.core.security import hash_password
from app.db.models.auth import RefreshToken, User
from app.db.session import get_db_session
from app.infra.nats_bus import NullEventBus
from app.main import create_app
from app.repositories.auth_repo import AuthRepository
from app.repositories.catalog_repo import CatalogRepository
from app.services.auth_service import AuthService, LoginRateLimiter

pytestmark = pytest.mark.integration

REPO_ROOT = Path(__file__).resolve().parents[2]


async def test_login_rechecks_fresh_user_after_scrypt_and_blocks_toctou_deactivation(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = AuthRepository(db_session)
    user = await repo.create_user(
        username="toctou_user",
        display_name="TOCTOU User",
        password_hash=hash_password("InitialPass123!"),
        role="member",
    )
    await db_session.commit()

    # Simulate a concurrent SQL UPDATE deactivating the user BEFORE post-scrypt get_user_by_id_fresh,
    # directly proving populate_existing=True bypasses the stale identity-map User instance.
    real_get_fresh = repo.get_user_by_id_fresh

    async def _deactivate_before_fresh_read(user_id, *, for_share: bool = False):  # type: ignore[no-untyped-def]
        await db_session.execute(
            update(User).where(User.id == user_id).values(is_active=False).execution_options(synchronize_session=False)
        )
        return await real_get_fresh(user_id, for_share=for_share)

    monkeypatch.setattr(repo, "get_user_by_id_fresh", _deactivate_before_fresh_read)

    svc = AuthService(repo=repo, rate_limiter=LoginRateLimiter(max_attempts=5))
    with pytest.raises(UnauthorizedError):
        await svc.login(username="toctou_user", password="InitialPass123!", client_ip="203.0.113.55")

    # Zero refresh tokens must have been minted for the deactivated account.
    cnt = int(
        (
            await db_session.execute(
                select(func.count()).select_from(RefreshToken).where(RefreshToken.user_id == user.id)
            )
        ).scalar_one()
    )
    assert cnt == 0


async def test_refresh_uses_fresh_user_lock_order_and_enchant_search_filters_base_min_tier(
    db_session: AsyncSession,
) -> None:
    auth_repo = AuthRepository(db_session)
    user = await auth_repo.create_user(
        username="search_tester",
        display_name="Search Tester",
        password_hash=hash_password("Stage78Pass123!"),
        role="admin",
    )
    svc = AuthService(repo=auth_repo, rate_limiter=LoginRateLimiter(max_attempts=5))
    issued = await svc.login(username="search_tester", password="Stage78Pass123!", client_ip="203.0.113.70")
    await db_session.commit()

    # Normal refresh succeeds and returns rotated token with current token_version
    ref1 = await svc.refresh(issued.refresh_token)
    assert ref1.session is not None
    assert ref1.session.user.id == user.id
    assert ref1.session.refresh_token != issued.refresh_token
    await db_session.commit()

    # Seed T2..T8 armor with @0..@4 enchant variants (35 rows -> would flood limit=25 without base_only/min_tier)
    catalog_repo = CatalogRepository(db_session)
    items: list[CatalogItemRecord] = []
    idx = 1000
    for tier in range(2, 9):
        for ench in range(5):
            uid = f"T{tier}_ARMOR_PLATE_SET1" + (f"@{ench}" if ench > 0 else "")
            items.append(
                CatalogItemRecord(uid, idx, f"T{tier} Soldier Armor", f"Броня солдата T{tier}", tier, ench, "ARMOR")
            )
            idx += 1
    await catalog_repo.upsert_items(items)
    await db_session.flush()

    app = create_app(event_bus=NullEventBus(), env="dev")

    async def _override_db() -> AsyncGenerator[AsyncSession, None]:
        yield db_session

    app.dependency_overrides[get_db_session] = _override_db
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        r_login = await client.post(
            "/api/v1/auth/login",
            json={"username": "search_tester", "password": "Stage78Pass123!"},
        )
        assert r_login.status_code == 200

        r_search = await client.get(
            "/api/v1/math/items/search",
            params={"q": "броня солдата", "limit": 50, "base_only": "true", "min_tier": 4},
        )
        assert r_search.status_code == 200
        hits = r_search.json()
        assert [h["unique_name"] for h in hits] == [
            "T4_ARMOR_PLATE_SET1",
            "T5_ARMOR_PLATE_SET1",
            "T6_ARMOR_PLATE_SET1",
            "T7_ARMOR_PLATE_SET1",
            "T8_ARMOR_PLATE_SET1",
        ]

        # Explicit tier below min_tier returns empty cleanly
        r_below = await client.get(
            "/api/v1/math/items/search",
            params={"q": "броня солдата T2", "limit": 50, "base_only": "true", "min_tier": 4},
        )
        assert r_below.status_code == 200
        assert r_below.json() == []

        # Raw enchanted Albion ID still matches even when base_only=true
        r_raw_ench = await client.get(
            "/api/v1/math/items/search",
            params={"q": "T6_ARMOR_PLATE_SET1@2", "limit": 50, "base_only": "true", "min_tier": 4},
        )
        assert r_raw_ench.status_code == 200
        assert [h["unique_name"] for h in r_raw_ench.json()] == ["T6_ARMOR_PLATE_SET1@2"]

        # UI polish parity check on dashboard.js
        js = (REPO_ROOT / "app" / "web" / "static" / "dashboard.js").read_text(encoding="utf-8")
        assert ".innerHTML" not in js
        assert "base_only=true&min_tier=4" in js
        assert "· эфф. " in js
        assert "capesAodpBtn.disabled = true" in js
        assert "cookAodpBtn.disabled = true" in js
        assert "enchAodpBtn.disabled = true" in js
