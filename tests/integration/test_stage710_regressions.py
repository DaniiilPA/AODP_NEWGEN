"""Stage 7.10 integration regressions: live craft run (is_bought, live cost/profit, station_fee drift,
duplicate combined_planned_qty), enchant my_buy_orders, Cache-Control: no-store on /api/v1/math/*,
Web UI/JS hardening contracts, notifier idle without token, and watcher 30s heartbeat.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies import ACCESS_COOKIE_NAME, CSRF_COOKIE_NAME
from app.core.catalog_parser import CatalogItemRecord
from app.core.math_engine.types import CraftRecipeSpec, IngredientNeed
from app.core.normalization import NormalizedMarketOrder
from app.core.security import hash_password
from app.db.session import get_db_session
from app.infra.nats_bus import NullEventBus
from app.main import create_app
from app.repositories.auth_repo import AuthRepository
from app.repositories.catalog_repo import CatalogRepository
from app.repositories.market_repo import MarketRepository
from app.repositories.math_repo import MathRepository
from app.repositories.tracking_repo import TrackingRepository
from app.schemas.tracking import TrackedOrderCreate
from app.workers import tg_notifier as tg_notifier_mod
from app.workers.order_watcher import OrderWatcherWorker
from tests.conftest import FakeEventBus

pytestmark = pytest.mark.integration

REPO_ROOT = Path(__file__).resolve().parents[2]


def _build_client(db_session: AsyncSession) -> httpx.AsyncClient:
    app = create_app(event_bus=NullEventBus(), env="dev")

    async def _override_db() -> AsyncGenerator[AsyncSession, None]:
        yield db_session

    app.dependency_overrides[get_db_session] = _override_db
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
        follow_redirects=False,
    )


async def test_live_craft_run_bought_toggle_live_totals_station_fee_and_duplicates(
    db_session: AsyncSession,
) -> None:
    now = datetime.now(UTC)
    auth_repo = AuthRepository(db_session)
    await auth_repo.create_user(
        username="stage710_tester",
        display_name="Stage 7.10",
        password_hash=hash_password("StrongPass123!"),
        role="admin",
    )

    catalog_repo = CatalogRepository(db_session)
    market_repo = MarketRepository(db_session)
    math_repo = MathRepository(db_session)
    tracking_repo = TrackingRepository(db_session)

    await catalog_repo.upsert_items(
        [
            CatalogItemRecord("T5_CAPE", 1, "Adept's Cape", "Плащ адепта", 5, 0, "CAPE"),
            CatalogItemRecord("T5_CAPEITEM_FW_THETFORD_BP", 2, "Thetford Crest", "Герб Тетфорда", 5, 0, "CAPEITEM"),
            CatalogItemRecord("T1_FACTION_SWAMP_TOKEN_1", 3, "Vineheart", "Сердце лозы", 1, 0, "TOKEN"),
            CatalogItemRecord("T6_RUNE", 4, "Master's Rune", "Руна", 6, 0, "RUNE"),
            CatalogItemRecord("T6_ARMOR_PLATE_HELL", 5, "Demon Armor", "Демоническая броня", 6, 0, "ARMOR"),
        ]
    )
    await math_repo.upsert_recipes(
        [
            CraftRecipeSpec(
                item_id="T5_CAPEITEM_FW_THETFORD",
                category="cape",
                tier=5,
                enchant=0,
                amount_crafted=1,
                crafting_focus=0,
                item_value=2000,  # station fee @ 400/100 = 2000 * 0.1125 * 4 = 900
                ingredients=(
                    IngredientNeed("T5_CAPE", 1, returnable=False),
                    IngredientNeed("T5_CAPEITEM_FW_THETFORD_BP", 1, returnable=False),
                    IngredientNeed("T1_FACTION_SWAMP_TOKEN_1", 1, returnable=False),
                ),
            )
        ]
    )
    await market_repo.upsert_orders(
        [
            # Components: 20k + 30k + 50k = 100k (without buy fee)
            NormalizedMarketOrder(
                1001, "T5_CAPE", "0007", 1, "request", 20_000, 50, now + timedelta(days=5), "my_client"
            ),
            NormalizedMarketOrder(
                1002,
                "T5_CAPEITEM_FW_THETFORD_BP",
                "0007",
                1,
                "request",
                30_000,
                50,
                now + timedelta(days=5),
                "my_client",
            ),
            NormalizedMarketOrder(
                1003, "T1_FACTION_SWAMP_TOKEN_1", "0007", 1, "request", 50_000, 50, now + timedelta(days=5), "my_client"
            ),
            # BM buy order: 4 units at 125_000 (net 4% = 120_000 -> +20_000 profit/unit at 100k cost)
            NormalizedMarketOrder(
                1004, "T5_CAPEITEM_FW_THETFORD", "3003", 1, "request", 125_000, 4, now + timedelta(days=5), "my_client"
            ),
        ],
        now=now,
    )
    # Active team BUY orders for enchant my_buy_orders block (Q1 included, Q2 excluded to match PriceResolver)
    await tracking_repo.create(
        TrackedOrderCreate(
            item_id="T6_RUNE",
            location_id="0007",
            quality=1,
            auction_type="request",
            my_price=110,
            my_amount=500,
            character_name="daniil_alt",
            my_order_id=77001,
        ),
        location_id="0007",
    )
    await tracking_repo.create(
        TrackedOrderCreate(
            item_id="T6_ARMOR_PLATE_HELL",
            location_id="1002",
            quality=1,
            auction_type="request",
            my_price=92_000,
            my_amount=2,
            character_name="friend_alt",
            my_order_id=77002,
        ),
        location_id="1002",
    )
    await tracking_repo.create(
        TrackedOrderCreate(
            item_id="T6_SOUL",
            location_id="0007",
            quality=2,
            auction_type="request",
            my_price=300,
            my_amount=50,
            character_name="q2_ignored",
            my_order_id=77003,
        ),
        location_id="0007",
    )
    await db_session.flush()

    async with _build_client(db_session) as client:
        r_login = await client.post(
            "/api/v1/auth/login", json={"username": "stage710_tester", "password": "StrongPass123!"}
        )
        assert r_login.status_code == 200
        csrf = client.cookies.get(CSRF_COOKIE_NAME)
        assert csrf is not None
        headers = {"X-CSRF-Token": csrf}

        # 1. Cache-Control: no-store on all /api/v1/math/* endpoints
        for path in (
            "/api/v1/math/capes-bm",
            "/api/v1/math/cooking",
            "/api/v1/math/enchant",
            "/api/v1/math/run",
            "/api/v1/math/overrides",
        ):
            resp = await client.get(path)
            assert resp.status_code == 200
            assert resp.headers.get("cache-control") == "no-store"

        # 2. Enchant response includes team's active my_buy_orders for runes and selected item
        r_ench = await client.get("/api/v1/math/enchant", params={"item_id": "T6_ARMOR_PLATE_HELL"})
        assert r_ench.status_code == 200
        my_buys = r_ench.json()["my_buy_orders"]
        assert {o["item_id"] for o in my_buys} == {"T6_RUNE", "T6_ARMOR_PLATE_HELL"}
        rune_buy = next(o for o in my_buys if o["item_id"] == "T6_RUNE")
        assert rune_buy["location_name"] == "Thetford"
        assert rune_buy["my_price"] == 110
        assert rune_buy["character_name"] == "daniil_alt"

        # 3. Add two duplicate cape entries (3 + 3 = 6 > 4 BM depth) to test combined_planned_qty and live totals
        add_payload = {
            "item_id": "T5_CAPEITEM_FW_THETFORD",
            "display_name": "T5.0 Плащ Тетфорда",
            "tier": 5,
            "enchant": 0,
            "faction": "thetford",
            "quantity": 3,
            "quality_bucket": "q1_q2",
            "craft_method": "craft_from_base",
            "components": {"T5_CAPE": 1, "T5_CAPEITEM_FW_THETFORD_BP": 1, "T1_FACTION_SWAMP_TOKEN_1": 1},
            "expected_unit_cost": 100_000,
            "expected_unit_sell": 120_000,
            "expected_total_profit": 60_000,
        }
        r_add1 = await client.post("/api/v1/math/run/items", json=add_payload, headers=headers)
        r_add2 = await client.post("/api/v1/math/run/items", json=add_payload, headers=headers)
        assert r_add1.status_code == 201 and r_add2.status_code == 201
        id1 = r_add1.json()["id"]
        id2 = r_add2.json()["id"]
        assert r_add1.json()["is_bought"] is False

        r_run = await client.get(
            "/api/v1/math/run",
            params={"include_buy_order_fee": "false", "cape_station_fee_per_100": "400"},
        )
        assert r_run.status_code == 200
        run_data = r_run.json()
        # Live unit cost = 100_000 + 900 station fee = 100_900
        assert run_data["items"][0]["live_unit_cost"] == 100_900
        assert run_data["items"][0]["combined_planned_qty"] == 6
        assert run_data["drifted_count"] == 2  # 6 planned > 4 BM profitable depth
        assert run_data["remaining_shopping_cost"] == 600_000

        # 4. Mark first item as bought -> disappears from shopping_list, remaining_shopping_cost drops in half
        r_buy = await client.patch(f"/api/v1/math/run/items/{id1}", json={"is_bought": True}, headers=headers)
        assert r_buy.status_code == 200
        assert r_buy.json()["is_bought"] is True
        assert r_buy.json()["is_crafted"] is False

        r_run_bought = await client.get("/api/v1/math/run", params={"include_buy_order_fee": "false"})
        assert r_run_bought.json()["remaining_shopping_cost"] == 300_000

        # 5. Raise heart override to 100_000 -> live_unit_cost jumps to 150_000 -> live_total_profit turns NEGATIVE!
        r_ov = await client.put(
            "/api/v1/math/overrides",
            json={"item_id": "T1_FACTION_SWAMP_TOKEN_1", "location_id": "", "unit_price": 100_000},
            headers=headers,
        )
        assert r_ov.status_code == 200

        r_run_loss = await client.get("/api/v1/math/run", params={"include_buy_order_fee": "false"})
        loss_data = r_run_loss.json()
        assert loss_data["items"][0]["live_unit_cost"] == 150_000
        # Net BM sell = 120_000 vs 150_000 cost -> -30_000 per unit * 6 = -180_000 live profit!
        assert loss_data["live_total_profit"] == -180_000
        assert loss_data["remaining_shopping_cost"] == 450_000  # 3 unbought * 150_000

        # 6. Mark second item as crafted -> automatically marks is_bought=True and empties shopping list
        r_craft = await client.patch(f"/api/v1/math/run/items/{id2}", json={"is_crafted": True}, headers=headers)
        assert r_craft.status_code == 200
        assert r_craft.json()["is_crafted"] is True
        assert r_craft.json()["is_bought"] is True
        r_run_done = await client.get("/api/v1/math/run", params={"include_buy_order_fee": "false"})
        assert r_run_done.json()["shopping_list"] == []
        assert r_run_done.json()["remaining_shopping_cost"] == 0

        # 7. Clear run & verify tiered BM ladder (2 profitable @ 150k + 10 unprofitable @ 80k) with 2 duplicate 3+3 rows
        # AND enchant_faction station_fee preservation (no fabricated profit, no double counting!)
        await client.delete("/api/v1/math/run", headers=headers)
        await client.delete(
            "/api/v1/math/overrides", params={"item_id": "T1_FACTION_SWAMP_TOKEN_1", "location_id": ""}, headers=headers
        )
        await market_repo.upsert_orders(
            [
                NormalizedMarketOrder(
                    1010,
                    "T5_CAPEITEM_FW_THETFORD@1",
                    "3003",
                    1,
                    "request",
                    150_000,
                    2,
                    now + timedelta(days=5),
                    "my_client",
                ),
                NormalizedMarketOrder(
                    1011,
                    "T5_CAPEITEM_FW_THETFORD@1",
                    "3003",
                    1,
                    "request",
                    80_000,
                    10,
                    now + timedelta(days=5),
                    "my_client",
                ),
                NormalizedMarketOrder(
                    1012, "T5_RUNE", "0007", 1, "request", 100, 1000, now + timedelta(days=5), "my_client"
                ),
            ],
            now=now,
        )
        # Path B (enchant_faction): base T5_CAPE (20k) + crest (30k) + heart (50k) + 96*100 rune (9_600) = 109_600
        # Wait: test pure 100k unit_cost on tiered ladder first (T5.1 with 0 rune or T5_CAPE+crest+heart = 100k)
        tiered_payload = {
            "item_id": "T5_CAPEITEM_FW_THETFORD@1",
            "display_name": "T5.1 Плащ Тетфорда",
            "tier": 5,
            "enchant": 1,
            "faction": "thetford",
            "quantity": 3,
            "quality_bucket": "q1_q2",
            "craft_method": "enchant_faction",
            "components": {"T5_CAPE": 1, "T5_CAPEITEM_FW_THETFORD_BP": 1, "T1_FACTION_SWAMP_TOKEN_1": 1},
            "expected_unit_cost": 100_000,
            "expected_unit_sell": 144_000,
            "expected_total_profit": 132_000,
        }
        assert (await client.post("/api/v1/math/run/items", json=tiered_payload, headers=headers)).status_code == 201
        assert (await client.post("/api/v1/math/run/items", json=tiered_payload, headers=headers)).status_code == 201

        r_tiered = await client.get(
            "/api/v1/math/run",
            params={"include_buy_order_fee": "false", "cape_station_fee_per_100": "0"},
        )
        t_data = r_tiered.json()
        # Row 1 consumes 2 @ 150k (+44k each = +88k) + 1 @ 80k (-23_200) = +64_800
        # Row 2 consumes 3 @ 80k (-23_200 each) = -69_600 -> total = -4_800 (NEVER fabricated +264_000!)
        assert t_data["items"][0]["live_total_profit"] == 64_800
        assert t_data["items"][1]["live_total_profit"] == -69_600
        assert t_data["live_total_profit"] == -4_800

        # With cape_station_fee_per_100=400, enchant_faction preserves base T5_CAPEITEM_FW_THETFORD fee (+900)
        r_tiered_fee = await client.get(
            "/api/v1/math/run",
            params={"include_buy_order_fee": "false", "cape_station_fee_per_100": "400"},
        )
        assert r_tiered_fee.json()["items"][0]["live_unit_cost"] == 100_900

        # 8. Excess planned quantity with ONLY 2 profitable BM orders (no lower orders) never fabricates profit
        await client.delete("/api/v1/math/run", headers=headers)
        await market_repo.upsert_orders(
            [
                NormalizedMarketOrder(
                    1013,
                    "T5_CAPEITEM_FW_THETFORD@2",
                    "3003",
                    1,
                    "request",
                    150_000,
                    2,
                    now + timedelta(days=5),
                    "my_client",
                )
            ],
            now=now,
        )
        shallow_payload = {
            **tiered_payload,
            "item_id": "T5_CAPEITEM_FW_THETFORD@2",
            "enchant": 2,
            "quantity": 6,
        }
        assert (await client.post("/api/v1/math/run/items", json=shallow_payload, headers=headers)).status_code == 201
        r_shallow = await client.get("/api/v1/math/run", params={"include_buy_order_fee": "false"})
        # Only 2 real BM orders exist (+44_000 * 2 = +88_000); 4 excess units contribute 0 (never +176_000)
        assert r_shallow.json()["live_total_profit"] == 88_000

        # 9. Expired access token on logout-all: 401 -> refresh -> retry logout-all succeeds and bumps token_version
        client.cookies.delete(ACCESS_COOKIE_NAME)
        r_lo_401 = await client.post("/api/v1/auth/logout-all", headers=headers)
        assert r_lo_401.status_code == 401
        r_ref = await client.post("/api/v1/auth/refresh", headers=headers)
        assert r_ref.status_code == 200
        fresh_csrf = client.cookies.get(CSRF_COOKIE_NAME)
        assert fresh_csrf is not None
        r_lo_ok = await client.post("/api/v1/auth/logout-all", headers={"X-CSRF-Token": fresh_csrf})
        assert r_lo_ok.status_code == 204
        user_after = await auth_repo.get_user_by_username("stage710_tester")
        assert user_after is not None and user_after.token_version == 2


def test_web_templates_and_dashboard_js_stage710_contracts() -> None:
    base_html = (REPO_ROOT / "app" / "web" / "templates" / "base.html").read_text(encoding="utf-8")
    capes_html = (REPO_ROOT / "app" / "web" / "templates" / "capes.html").read_text(encoding="utf-8")
    enchant_html = (REPO_ROOT / "app" / "web" / "templates" / "enchant.html").read_text(encoding="utf-8")
    js = (REPO_ROOT / "app" / "web" / "static" / "dashboard.js").read_text(encoding="utf-8")

    assert 'id="logout-all-btn"' in base_html
    assert 'id="capes-auto-refresh"' in capes_html
    assert 'id="ench-my-buys-card"' in enchant_html
    assert 'id="ench-bm-hint"' in enchant_html

    for expected in (
        "capesRequestSeq",
        "cookingRequestSeq",
        "enchantRequestSeq",
        "enchSearchSeq",
        "ovSearchSeq",
        "withStorageLockFallback",
        "isCsrfErrorResponse",
        "performLogout",
        "/api/v1/auth/logout-all",
        "is_bought",
        "remaining_shopping_cost",
        "live_total_profit",
        "combined_planned_qty",
        "my_buy_orders",
        '"24.8"',
        "Ничего не найдено",
        "tierSwitchSeq",
        'active.type !== "checkbox"',
        "resp.status === 401 || resp.status === 403",
    ):
        assert expected in js, f"Missing expected Stage 7.10 logic '{expected}' in dashboard.js"

    for forbidden in (".innerHTML", ".outerHTML", "insertAdjacentHTML", "document.write", "eval("):
        assert forbidden not in js


async def test_tg_notifier_idles_cleanly_without_token_and_watcher_heartbeat_30s(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    # 1. tg_notifier._run_main must NOT raise RuntimeError crash-loop when TELEGRAM_BOT_TOKEN is empty
    real_event = asyncio.Event()
    real_event.set()
    with monkeypatch.context() as mp:
        mp.setattr(tg_notifier_mod.settings, "TELEGRAM_BOT_TOKEN", "")
        mp.setattr(tg_notifier_mod.asyncio, "Event", lambda: real_event)
        await tg_notifier_mod._run_main()  # returns cleanly instead of raising

    # 2. OrderWatcherWorker defaults to 30s heartbeat interval and touches heartbeat in _heartbeat_loop
    hb_path = tmp_path / "watcher_healthy"
    bus = FakeEventBus()
    await bus.connect()
    worker = OrderWatcherWorker(
        session_factory=AsyncMock(),
        event_bus=bus,
        heartbeat_interval_seconds=0.02,
        heartbeat_path=hb_path,
    )
    default_worker = OrderWatcherWorker(session_factory=AsyncMock(), event_bus=bus)
    assert default_worker._heartbeat_interval == 30.0

    stop = asyncio.Event()
    task = asyncio.create_task(worker._heartbeat_loop(stop))
    await asyncio.sleep(0.06)
    stop.set()
    await task
    assert hb_path.exists()
