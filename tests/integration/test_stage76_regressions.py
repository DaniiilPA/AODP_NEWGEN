"""Stage 7.6 integration regressions: 1 GB VPS limits, DB tx release, token_version, rate-limit, Caddy, CLI."""

from __future__ import annotations

import asyncio
import io
import re
from collections.abc import AsyncGenerator, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies import ACCESS_COOKIE_NAME, CSRF_COOKIE_NAME
from app.core.catalog_parser import CatalogItemRecord
from app.core.math_engine.types import CraftRecipeSpec, IngredientNeed
from app.core.normalization import NormalizedMarketHistory
from app.core.security import hash_password
from app.db.session import get_db_session
from app.infra.aodp_rest_client import AodpPriceEntry
from app.infra.nats_bus import NullEventBus
from app.main import create_app
from app.repositories.auth_repo import AuthRepository
from app.repositories.catalog_repo import CatalogRepository
from app.repositories.market_repo import MarketRepository
from app.repositories.math_repo import MathRepository
from app.repositories.tracking_repo import TrackingRepository
from app.schemas.math import RefreshAodpRequest
from app.services import auth_service as auth_service_mod
from app.services.auth_service import AuthService, LoginRateLimiter
from app.services.catalog_service import CatalogService
from app.services.math_service import AodpCooldownTracker, MathService
from app.workers.tg.middlewares import AllowedChatsMiddleware
from app.workers.tg_notifier import build_dispatcher
from scripts import manage_users
from tests.conftest import FakeEventBus

pytestmark = pytest.mark.integration

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_docker_mem_budget_scrypt_semaphore_and_caddyfile_hardening() -> None:
    compose = (REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    # Extract mem_limit per service; steady-state 7 prod services (excluding one-shot migrate) must sum <= 896m.
    service_blocks = re.split(r"(?m)^  ([a-z_]+):\s*$", compose)
    mem_by_service: dict[str, int] = {}
    for idx in range(1, len(service_blocks), 2):
        svc_name = service_blocks[idx]
        body = service_blocks[idx + 1]
        m = re.search(r"mem_limit:\s*(\d+)m", body)
        if m:
            mem_by_service[svc_name] = int(m.group(1))

    steady_services = ("postgres", "nats", "api", "ingestor", "watcher", "notifier", "caddy")
    assert set(steady_services).issubset(mem_by_service)
    total_mb = sum(mem_by_service[s] for s in steady_services)
    assert total_mb <= 896, f"Expected steady-state RAM budget <= 896m, got {total_mb}m: {mem_by_service}"
    assert "urllib.request" not in compose
    assert "socket.create_connection" in compose
    assert "GOMEMLIMIT: 32MiB" in compose
    assert auth_service_mod._SCRYPT_SEMAPHORE._value == 1

    caddy = (REPO_ROOT / "Caddyfile").read_text(encoding="utf-8")
    assert 'Strict-Transport-Security "max-age=31536000; includeSubDomains"' in caddy
    assert 'X-Content-Type-Options "nosniff"' in caddy
    assert "request>headers>X-Csrf-Token replace [REDACTED]" in caddy
    assert "path /" in caddy


async def test_token_version_revokes_access_jwt_immediately_and_logout_no_store(db_session: AsyncSession) -> None:
    repo = AuthRepository(db_session)
    await repo.create_user(
        username="daniil",
        display_name="Daniil",
        password_hash=hash_password("StrongPass123!"),
        role="admin",
    )
    await db_session.flush()

    app = create_app(event_bus=NullEventBus(), env="dev")
    app.state.login_rate_limiter = LoginRateLimiter(max_attempts=5, window_seconds=900)

    async def _override_db() -> AsyncGenerator[AsyncSession, None]:
        yield db_session

    app.dependency_overrides[get_db_session] = _override_db

    async with (
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as browser_a,
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as browser_b,
    ):
        r_a = await browser_a.post("/api/v1/auth/login", json={"username": "daniil", "password": "StrongPass123!"})
        r_b = await browser_b.post("/api/v1/auth/login", json={"username": "daniil", "password": "StrongPass123!"})
        assert r_a.status_code == 200 and r_b.status_code == 200
        csrf_a = browser_a.cookies.get(CSRF_COOKIE_NAME)
        assert csrf_a is not None

        # Both browsers access /me cleanly
        assert (await browser_a.get("/api/v1/auth/me")).status_code == 200
        assert (await browser_b.get("/api/v1/auth/me")).status_code == 200

        # Browser A triggers logout-all -> bumps token_version + sets Cache-Control: no-store
        r_all = await browser_a.post("/api/v1/auth/logout-all", headers={"X-CSRF-Token": csrf_a})
        assert r_all.status_code == 204
        assert r_all.headers.get("cache-control") == "no-store"

        # Browser B's unexpired access JWT is IMMEDIATELY rejected (401) without waiting 15 minutes!
        assert (await browser_b.get("/api/v1/auth/me")).status_code == 401
        assert (await browser_b.get("/api/v1/math/overrides")).status_code == 401

        # Fresh login issues token_version=2 and logout sets Cache-Control: no-store
        r_a2 = await browser_a.post("/api/v1/auth/login", json={"username": "daniil", "password": "StrongPass123!"})
        assert r_a2.status_code == 200
        csrf_a2 = browser_a.cookies.get(CSRF_COOKIE_NAME)
        assert csrf_a2 is not None
        r_out = await browser_a.post("/api/v1/auth/logout", headers={"X-CSRF-Token": csrf_a2})
        assert r_out.status_code == 204
        assert r_out.headers.get("cache-control") == "no-store"


async def test_remote_dos_rate_limit_isolation_and_member_force_aodp_forbidden(db_session: AsyncSession) -> None:
    repo = AuthRepository(db_session)
    await repo.create_user(
        username="member1",
        display_name="Member 1",
        password_hash=hash_password("MemberPass123!"),
        role="member",
    )
    await repo.create_user(
        username="admin1",
        display_name="Admin 1",
        password_hash=hash_password("AdminPass123!"),
        role="admin",
    )
    await db_session.flush()

    now = datetime.now(UTC)

    class _TxCheckingAodp:
        def __init__(self) -> None:
            self.calls: list[list[str]] = []
            self.in_tx_during_fetch: list[bool] = []

        async def fetch_prices(
            self,
            item_ids: Sequence[str],
            *,
            location_ids: Sequence[str],
            qualities: Sequence[int] = (1,),
        ) -> list[AodpPriceEntry]:
            self.calls.append(list(item_ids))
            self.in_tx_during_fetch.append(db_session.in_transaction())
            return [
                AodpPriceEntry(
                    item_id=item_ids[0],
                    location_id=location_ids[0],
                    quality=qualities[0],
                    sell_price_min=15_000,
                    sell_price_min_at=now,
                    buy_price_max=11_000,
                    buy_price_max_at=now,
                )
            ]

    fake_aodp = _TxCheckingAodp()
    app = create_app(event_bus=NullEventBus(), aodp_client=fake_aodp, env="dev")
    app.state.aodp_rest_client = fake_aodp
    app.state.aodp_cooldown_tracker = AodpCooldownTracker()
    app.state.login_rate_limiter = LoginRateLimiter(max_attempts=2, window_seconds=900)

    async def _override_db() -> AsyncGenerator[AsyncSession, None]:
        yield db_session

    app.dependency_overrides[get_db_session] = _override_db

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        # Attacker IP exhausts (198.51.100.99, member1)
        for _ in range(2):
            r_bad = await client.post(
                "/api/v1/auth/login",
                json={"username": "member1", "password": "WrongPassword!"},
                headers={"X-Forwarded-For": "198.51.100.99"},
            )
            assert r_bad.status_code == 401
        assert (
            await client.post(
                "/api/v1/auth/login",
                json={"username": "member1", "password": "MemberPass123!"},
                headers={"X-Forwarded-For": "198.51.100.99"},
            )
        ).status_code == 429

        # Legitimate member1 from a different IP logs in without being DoS-locked!
        r_ok = await client.post(
            "/api/v1/auth/login",
            json={"username": "member1", "password": "MemberPass123!"},
            headers={"X-Forwarded-For": "203.0.113.5"},
        )
        assert r_ok.status_code == 200
        csrf_m = client.cookies.get(CSRF_COOKIE_NAME)
        assert csrf_m is not None

        # Member cannot use force=True on /api/v1/math/refresh-aodp -> 403
        r_force_m = await client.post(
            "/api/v1/math/refresh-aodp",
            json={"item_ids": ["T5_CAPE"], "force": True},
            headers={"X-CSRF-Token": csrf_m},
        )
        assert r_force_m.status_code == 403

        # Member CAN refresh with force=False -> 200 AND DB transaction was released before HTTP fetch!
        r_normal_m = await client.post(
            "/api/v1/math/refresh-aodp",
            json={"item_ids": ["T5_CAPE"], "force": False},
            headers={"X-CSRF-Token": csrf_m},
        )
        assert r_normal_m.status_code == 200
        assert fake_aodp.in_tx_during_fetch == [False]

        # Admin CAN use force=True -> 200 and also releases DB transaction before HTTP fetch!
        r_adm = await client.post(
            "/api/v1/auth/login",
            json={"username": "admin1", "password": "AdminPass123!"},
            headers={"X-Forwarded-For": "203.0.113.6"},
        )
        assert r_adm.status_code == 200
        csrf_a = client.cookies.get(CSRF_COOKIE_NAME)
        assert csrf_a is not None
        r_force_a = await client.post(
            "/api/v1/math/refresh-aodp",
            json={"item_ids": ["T5_CAPE"], "force": True},
            headers={"X-CSRF-Token": csrf_a},
        )
        assert r_force_a.status_code == 200
        assert r_force_a.json()["fetched_item_count"] == 1
        assert fake_aodp.in_tx_during_fetch == [False, False]


async def test_db_tx_released_during_scrypt_catalog_xml_and_concurrent_aodp_dedup(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. AuthService.login() releases read-only DB transaction before running scrypt
    auth_repo = AuthRepository(db_session)
    await auth_repo.create_user(
        username="scrypt_check",
        display_name="Scrypt Check",
        password_hash=hash_password("ScryptPass123!"),
        role="member",
    )
    await db_session.commit()

    tx_states_during_scrypt: list[bool] = []
    real_verify = auth_service_mod.verify_password

    def _spy_verify(password: str, stored_hash: str) -> bool:
        tx_states_during_scrypt.append(db_session.in_transaction())
        return real_verify(password, stored_hash)

    monkeypatch.setattr(auth_service_mod, "verify_password", _spy_verify)
    auth_svc = AuthService(repo=auth_repo, rate_limiter=LoginRateLimiter(max_attempts=5))
    issued = await auth_svc.login(username="scrypt_check", password="ScryptPass123!", client_ip="203.0.113.9")
    assert issued.user.username == "scrypt_check"
    assert tx_states_during_scrypt == [False]

    # 2. CatalogService.sync_all() commits items/locations so NO write tx is open during items.xml download
    tx_state_during_xml: list[bool] = []

    class _TxCheckingDumpsFetcher:
        async def fetch_items_json(self) -> list[dict[str, Any]]:
            return [{"Index": "10", "UniqueName": "T5_CAPE"}]

        async def fetch_world_txt(self) -> str:
            return "0007: Thetford Market"

        async def fetch_items_xml_recipes(self) -> list[CraftRecipeSpec]:
            tx_state_during_xml.append(db_session.in_transaction())
            return [
                CraftRecipeSpec(
                    item_id="T5_CAPE",
                    category="cape",
                    tier=5,
                    enchant=0,
                    amount_crafted=1,
                    crafting_focus=100,
                    item_value=256,
                    ingredients=(IngredientNeed("T5_CLOTH", 4, returnable=True),),
                )
            ]

    cat_svc = CatalogService(
        CatalogRepository(db_session),
        _TxCheckingDumpsFetcher(),
        math_repo=MathRepository(db_session),
    )
    sync_res = await cat_svc.sync_all()
    assert sync_res.items_upserted == 1
    assert sync_res.recipes_upserted == 1
    assert tx_state_during_xml == [False]

    # 3. Concurrent refresh_missing_from_aodp calls dedup in-flight items -> only 1 upstream HTTP call
    gate = asyncio.Event()
    started = asyncio.Event()
    calls: list[list[str]] = []

    class _SlowAodp:
        async def fetch_prices(
            self,
            item_ids: Sequence[str],
            *,
            location_ids: Sequence[str],
            qualities: Sequence[int] = (1,),
        ) -> list[AodpPriceEntry]:
            calls.append(list(item_ids))
            started.set()
            await gate.wait()
            return []

    tracker = AodpCooldownTracker()
    math_svc = MathService(
        market_repo=MarketRepository(db_session),
        math_repo=MathRepository(db_session),
        catalog_repo=CatalogRepository(db_session),
        tracking_repo=TrackingRepository(db_session),
        aodp_client=_SlowAodp(),
        cooldown_tracker=tracker,
    )
    task1 = asyncio.create_task(math_svc.refresh_missing_from_aodp(RefreshAodpRequest(item_ids=["T6_CAPE"])))
    await started.wait()
    res2 = await math_svc.refresh_missing_from_aodp(RefreshAodpRequest(item_ids=["T6_CAPE"]))
    gate.set()
    res1 = await task1
    assert len(calls) == 1
    assert res1.fetched_item_count == 1
    assert res2.fetched_item_count == 0
    assert res2.skipped_cooldown_count == 1


async def test_sql_chunking_daily_volumes_cli_password_stdin_and_outer_middleware(
    db_session: AsyncSession,
    fake_event_bus: FakeEventBus,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime.now(UTC)

    # 1. CatalogRepository.get_items_by_unique_names handles >500 items across chunks
    cat_repo = CatalogRepository(db_session)
    await cat_repo.upsert_items([CatalogItemRecord("T4_RUNE", 1, "Rune", "Руна", 4, 0, "TOKEN")])
    many_names = ["T4_RUNE", *(f"T4_FAKE_{i}" for i in range(600))]
    found = await cat_repo.get_items_by_unique_names(many_names)
    assert list(found.keys()) == ["T4_RUNE"]

    # 2. MarketRepository.get_daily_volumes_batch with quality IN (1..5)
    market_repo = MarketRepository(db_session)
    await market_repo.upsert_histories(
        [
            NormalizedMarketHistory(
                item_id="T4_RUNE",
                location_id="3003",
                quality=q,
                timescale=1,
                bucket_timestamp=now - timedelta(days=1),
                item_count=14,
                avg_price=100,
                source="aodp_nats",
            )
            for q in (1, 3)
        ]
    )
    vols = await market_repo.get_daily_volumes_batch(item_ids=["T4_RUNE"], location_ids=["3003"], now=now, days=7)
    assert vols[("T4_RUNE", "3003")] == 14  # 28 / 2 observed days (yesterday..today)

    # 3. manage_users CLI rejects old --password flag and supports --password-stdin
    with pytest.raises(SystemExit):
        manage_users._parse_args(["create", "--username", "x", "--password", "leak"])
    parsed = manage_users._parse_args(["set-password", "--username", "x", "--password-stdin"])
    assert parsed.password_stdin is True
    monkeypatch.setattr(manage_users.sys, "stdin", io.StringIO("StdinSecret123!\n"))
    assert manage_users._prompt_password(from_stdin=True) == "StdinSecret123!"

    # 4. AllowedChatsMiddleware is registered as outer_middleware on both message and callback_query
    dp = build_dispatcher(
        session_factory=None,  # type: ignore[arg-type]
        event_bus=fake_event_bus,
        allowed_chat_ids=[999001],
    )
    assert any(isinstance(mw, AllowedChatsMiddleware) for mw in dp.message.outer_middleware)
    assert any(isinstance(mw, AllowedChatsMiddleware) for mw in dp.callback_query.outer_middleware)

    # 5. Access cookie with bumped token_version fails after repo.bump_token_version (as called by manage_users)
    auth_repo = AuthRepository(db_session)
    user = await auth_repo.create_user(
        username="cli_user",
        display_name="CLI User",
        password_hash=hash_password("OldSecret123!"),
        role="member",
    )
    auth_svc = AuthService(repo=auth_repo)
    session_1 = await auth_svc.login(username="cli_user", password="OldSecret123!", client_ip="203.0.113.10")
    assert (await auth_svc.authenticate_access_token(session_1.access_token)).id == user.id
    await auth_repo.bump_token_version(user.id)
    with pytest.raises(Exception, match="no longer valid"):
        await auth_svc.authenticate_access_token(session_1.access_token)
    assert ACCESS_COOKIE_NAME == "albion_access_token"
