"""Stage 7.5 integration regressions: AODP quote freshness, BM ghost filtering, Path B, Cooking FCE/outliers, Enchant BM, and Craft Run live drift."""

from __future__ import annotations

import uuid
from collections.abc import AsyncGenerator
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies import get_current_user, verify_csrf
from app.core.math_engine.types import CraftRecipeSpec, IngredientNeed
from app.core.normalization import NormalizedMarketOrder
from app.db.models.auth import User
from app.db.session import get_db_session
from app.infra.nats_bus import NullEventBus
from app.main import create_app
from app.repositories.market_repo import MarketRepository
from app.repositories.math_repo import AodpSnapshotWrite, MathRepository
from app.services.math_service import AodpCooldownTracker

pytestmark = pytest.mark.integration


def _build_client(db_session: AsyncSession) -> httpx.AsyncClient:
    app = create_app(event_bus=NullEventBus(), env="dev")
    app.state.aodp_cooldown_tracker = AodpCooldownTracker()

    async def _override_db() -> AsyncGenerator[AsyncSession, None]:
        yield db_session

    fake_user = User(
        id=uuid.uuid4(),
        username="stage75_tester",
        display_name="Stage 7.5 Tester",
        password_hash="scrypt$n=16384,r=8,p=1$00$00",
        role="admin",
        is_active=True,
    )
    app.dependency_overrides[get_db_session] = _override_db
    app.dependency_overrides[get_current_user] = lambda: fake_user
    app.dependency_overrides[verify_csrf] = lambda: None
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


async def _seed_order(
    market_repo: MarketRepository,
    *,
    order_id: int,
    item_id: str,
    location_id: str,
    auction_type: str,
    unit_price: int,
    amount: int = 5,
    quality: int = 1,
    source: str = "my_client",
    updated_at: datetime,
    now: datetime,
) -> None:
    await market_repo.upsert_orders(
        [
            NormalizedMarketOrder(
                order_id=order_id,
                item_id=item_id,
                location_id=location_id,
                quality=quality,
                auction_type=auction_type,
                unit_price=unit_price,
                amount=amount,
                expires_at=now + timedelta(days=7),
                source=source,
            )
        ],
        now=updated_at,
    )


async def test_aodp_snapshot_rejects_stale_quote_timestamps_even_when_recently_fetched(
    db_session: AsyncSession,
) -> None:
    now = datetime.now(UTC)
    math_repo = MathRepository(db_session)

    # Recently fetched (fetched_at = now), BUT AODP's actual observation timestamps are 72h old or None!
    await math_repo.upsert_aodp_snapshots(
        [
            AodpSnapshotWrite(
                item_id="T5_CAPE",
                location_id="0007",
                quality=1,
                sell_price_min=15_000,
                sell_price_min_at=now - timedelta(hours=72),
                buy_price_max=10_000,
                buy_price_max_at=now - timedelta(hours=72),
            ),
            AodpSnapshotWrite(
                item_id="T5_CAPE",
                location_id="1002",
                quality=1,
                sell_price_min=14_000,
                sell_price_min_at=None,
                buy_price_max=11_000,
                buy_price_max_at=None,
            ),
            # Fresh timestamped snapshot for crest must be accepted
            AodpSnapshotWrite(
                item_id="T5_CAPEITEM_FW_THETFORD_BP",
                location_id="0007",
                quality=1,
                sell_price_min=35_000,
                sell_price_min_at=now - timedelta(hours=2),
                buy_price_max=25_000,
                buy_price_max_at=now - timedelta(hours=2),
            ),
        ],
        fetched_at=now,
    )

    async with _build_client(db_session) as client:
        r = await client.get("/api/v1/math/capes-bm", params={"tiers": "5", "factions": "thetford"})
        assert r.status_code == 200
        body = r.json()
        checklist_ids = {c["item_id"] for c in body["scan_checklist"]}
        assert "T5_CAPE" in checklist_ids  # stale quote timestamps rejected -> needs_input
        assert "T5_CAPEITEM_FW_THETFORD_BP" not in checklist_ids  # fresh timestamp accepted


async def test_bm_ghost_nats_order_excluded_under_fresh_scan_and_path_b_with_station_fee(
    db_session: AsyncSession,
) -> None:
    now = datetime.now(UTC)
    market_repo = MarketRepository(db_session)
    math_repo = MathRepository(db_session)

    # Seed cape recipe item_value for Toolmaker station fee check
    await math_repo.upsert_recipes(
        [
            CraftRecipeSpec(
                item_id="T5_CAPEITEM_FW_THETFORD",
                category="cape",
                tier=5,
                enchant=0,
                amount_crafted=1,
                crafting_focus=0,
                item_value=1000,
                ingredients=(IngredientNeed("T5_CAPE", 1, returnable=False),),
            ),
            CraftRecipeSpec(
                item_id="T5_CAPEITEM_FW_THETFORD@1",
                category="cape",
                tier=5,
                enchant=1,
                amount_crafted=1,
                crafting_focus=0,
                item_value=2000,
                ingredients=(IngredientNeed("T5_CAPE@1", 1, returnable=False),),
            ),
        ]
    )

    # Seed component buy prices: T5_CAPE@1 is expensive (80k), T5_CAPE is 10k, T5_RUNE is 100 -> Path B wins on .1
    for oid, item_id, price in [
        (5101, "T5_CAPE", 10_000),
        (5102, "T5_CAPE@1", 80_000),
        (5103, "T5_RUNE", 100),
        (5104, "T5_CAPEITEM_FW_THETFORD_BP", 25_000),
        (5105, "T1_FACTION_SWAMP_TOKEN_1", 35_000),
    ]:
        await _seed_order(
            market_repo,
            order_id=oid,
            item_id=item_id,
            location_id="0007",
            auction_type="request",
            unit_price=price,
            updated_at=now,
            now=now,
        )

    # Live BM scan for T5_CAPEITEM_FW_THETFORD:
    # - Fresh Q1 order from my_client (2m ago, qty 2)
    # - Stale 20h-old Q2 ghost order from aodp_nats (qty 9) -> MUST be filtered out!
    # - 30h-old Q3 order (> 24h) -> MUST be dropped at SQL level!
    await _seed_order(
        market_repo,
        order_id=5201,
        item_id="T5_CAPEITEM_FW_THETFORD",
        location_id="3003",
        auction_type="request",
        unit_price=120_000,
        amount=2,
        quality=1,
        source="my_client",
        updated_at=now - timedelta(minutes=2),
        now=now,
    )
    await _seed_order(
        market_repo,
        order_id=5202,
        item_id="T5_CAPEITEM_FW_THETFORD",
        location_id="3003",
        auction_type="request",
        unit_price=150_000,
        amount=9,
        quality=2,
        source="aodp_nats",
        updated_at=now - timedelta(hours=20),
        now=now,
    )
    await _seed_order(
        market_repo,
        order_id=5203,
        item_id="T5_CAPEITEM_FW_THETFORD",
        location_id="3003",
        auction_type="request",
        unit_price=180_000,
        amount=4,
        quality=3,
        source="aodp_nats",
        updated_at=now - timedelta(hours=30),
        now=now,
    )

    async with _build_client(db_session) as client:
        r = await client.get(
            "/api/v1/math/capes-bm",
            params={
                "tiers": "5",
                "factions": "thetford",
                "include_buy_order_fee": "false",
                "cape_station_fee_per_100": "400",
            },
        )
        assert r.status_code == 200
        rows = {row["item_id"]: row for row in r.json()["rows"]}

        row0 = rows["T5_CAPEITEM_FW_THETFORD"]
        assert row0["bm_freshness"] == "fresh"
        assert row0["q1_q2"]["profitable_qty"] == 2  # 20h Q2 ghost NOT included!
        assert row0["q1_q2"]["q_low_profitable_qty"] == 2
        assert row0["q1_q2"]["q_high_profitable_qty"] == 0
        assert row0["q3_q4"]["total_buy_qty"] == 0  # 30h Q3 dropped by updated_at >= 24h cutoff
        assert row0["station_fee"] == 450
        assert row0["unit_cost"] == 70_450

        row1 = rows["T5_CAPEITEM_FW_THETFORD@1"]
        assert row1["craft_method"] == "enchant_faction"
        assert row1["path_b_cost"] < row1["path_a_cost"]
        assert row1["unit_cost"] == 70_450 + 9_600
        assert row1["station_fee"] == 450


async def test_cooking_sauce_override_fce_use_focus_and_sell_outlier_filter(
    db_session: AsyncSession,
) -> None:
    now = datetime.now(UTC)
    market_repo = MarketRepository(db_session)
    math_repo = MathRepository(db_session)

    await math_repo.upsert_recipes(
        [
            CraftRecipeSpec(
                item_id="T7_MEAL_OMELETTE_AVALON@2",
                category="food",
                tier=7,
                enchant=2,
                amount_crafted=10,
                crafting_focus=1000,
                item_value=1080,
                ingredients=(
                    IngredientNeed("T7_MEAT", 10, returnable=True),
                    IngredientNeed("T1_FISHSAUCE_LEVEL2", 10, returnable=True),
                ),
            )
        ]
    )

    for oid, item_id, loc, side, price in [
        (5301, "T1_FISHCHOPS", "0007", "request", 200),
        (5302, "T1_SEAWEED", "0007", "request", 400),
        (5303, "T7_MEAT", "0007", "request", 500),
        # 3 normal cities + 1 troll 500k listing in Brecilien
        (5304, "T7_MEAL_OMELETTE_AVALON@2", "0007", "offer", 100_000),
        (5305, "T7_MEAL_OMELETTE_AVALON@2", "1002", "offer", 105_000),
        (5306, "T7_MEAL_OMELETTE_AVALON@2", "2004", "offer", 110_000),
        (5307, "T7_MEAL_OMELETTE_AVALON@2", "5003", "offer", 500_000),
    ]:
        await _seed_order(
            market_repo,
            order_id=oid,
            item_id=item_id,
            location_id=loc,
            auction_type=side,
            unit_price=price,
            updated_at=now,
            now=now,
        )

    # Manual override on T1_FISHSAUCE_LEVEL2 higher than craft cost (45*200 + 3*400 = 10_200)
    await math_repo.upsert_override(item_id="T1_FISHSAUCE_LEVEL2", location_id="", unit_price=15_000)

    async with _build_client(db_session) as client:
        r_fce = await client.get(
            "/api/v1/math/cooking",
            params={
                "rrr_pct": "47.9",
                "include_buy_order_fee": "false",
                "focus_cost_efficiency": "10000",
                "use_focus": "true",
            },
        )
        assert r_fce.status_code == 200
        data = r_fce.json()
        s2 = next(s for s in data["sauces"] if s["item_id"] == "T1_FISHSAUCE_LEVEL2")
        assert s2["recommended_method"] == "buy"
        assert s2["effective_cost"] == 15_000

        dish = data["dishes"][0]
        assert dish["best_sell_location_id"] == "2004"  # 500k Brecilien outlier filtered!
        assert dish["best_sell_price"] == 110_000
        assert dish["base_crafting_focus"] == 1000
        assert dish["effective_focus_cost"] == 500
        assert dish["crafting_focus"] == 500
        assert float(dish["silver_per_focus"]) > 0

        # use_focus=false suppresses silver_per_focus
        r_no_focus = await client.get(
            "/api/v1/math/cooking",
            params={"rrr_pct": "15.2", "use_focus": "false"},
        )
        assert r_no_focus.status_code == 200
        assert r_no_focus.json()["dishes"][0]["silver_per_focus"] is None


async def test_enchant_q1_isolation_0_to_2_and_bm_fast_sell_orders(
    db_session: AsyncSession,
) -> None:
    now = datetime.now(UTC)
    market_repo = MarketRepository(db_session)

    for oid, item_id, loc, side, price, qual in [
        (5401, "T6_RUNE", "0007", "request", 100, 1),
        (5402, "T6_SOUL", "0007", "request", 250, 1),
        (5403, "T6_RELIC", "0007", "request", 1000, 1),
        # Royal city Q1 base armor + Q5 high-priced outlier that must NOT be used for Q1 enchanting
        (5404, "T6_ARMOR_PLATE_HELL", "0007", "offer", 100_000, 1),
        (5405, "T6_ARMOR_PLATE_HELL@1", "0007", "offer", 140_000, 1),
        (5406, "T6_ARMOR_PLATE_HELL@1", "0007", "offer", 90_000, 5),  # Q5 cheap listing -> must be ignored!
        (5407, "T6_ARMOR_PLATE_HELL@2", "0007", "offer", 210_000, 1),
        # Black Market Q1 buy orders for bm_fast_sell mode
        (5408, "T6_ARMOR_PLATE_HELL@1", "3003", "request", 160_000, 1),
        (5409, "T6_ARMOR_PLATE_HELL@2", "3003", "request", 240_000, 1),
    ]:
        await _seed_order(
            market_repo,
            order_id=oid,
            item_id=item_id,
            location_id=loc,
            auction_type=side,
            unit_price=price,
            quality=qual,
            updated_at=now,
            now=now,
        )

    async with _build_client(db_session) as client:
        # Regular sell_order mode uses Q1 Royal prices and returns 5 steps including 0->2
        r_std = await client.get(
            "/api/v1/math/enchant",
            params={"tier": 6, "item_id": "T6_ARMOR_PLATE_HELL", "include_buy_order_fee": "false"},
        )
        assert r_std.status_code == 200
        steps_std = {(s["from_enchant"], s["to_enchant"]): s for s in r_std.json()["steps"]}
        assert set(steps_std) == {(0, 1), (1, 2), (2, 3), (0, 2), (1, 3), (0, 3)}
        assert steps_std[(0, 1)]["target_market_price"] == 140_000  # Q5 90k ignored!
        assert steps_std[(0, 2)]["materials_cost"] == 192 * (100 + 250)
        assert steps_std[(0, 2)]["target_market_price"] == 210_000

        # bm_fast_sell mode reads BM (3003) Q1 buy orders with 4% tax
        r_bm = await client.get(
            "/api/v1/math/enchant",
            params={
                "tier": 6,
                "item_id": "T6_ARMOR_PLATE_HELL",
                "include_buy_order_fee": "false",
                "sell_tax_mode": "bm_fast_sell",
            },
        )
        assert r_bm.status_code == 200
        steps_bm = {(s["from_enchant"], s["to_enchant"]): s for s in r_bm.json()["steps"]}
        assert steps_bm[(0, 1)]["target_market_price"] == 160_000
        assert steps_bm[(0, 1)]["net_sell_revenue"] == 153_600  # 4% BM tax
        assert steps_bm[(0, 2)]["target_market_price"] == 240_000
        assert steps_bm[(0, 2)]["net_sell_revenue"] == 230_400


async def test_craft_run_drift_uses_live_component_costs_and_sums_duplicate_rows(
    db_session: AsyncSession,
) -> None:
    now = datetime.now(UTC)
    market_repo = MarketRepository(db_session)

    # BM has 4 units at 120k (net 115_200 after 4% tax)
    await _seed_order(
        market_repo,
        order_id=5501,
        item_id="T5_CAPEITEM_FW_THETFORD",
        location_id="3003",
        auction_type="request",
        unit_price=120_000,
        amount=4,
        quality=1,
        updated_at=now,
        now=now,
    )
    # Initial component prices = 10k + 30k + 40k = 80k -> profitable
    for oid, item_id, price in [
        (5502, "T5_CAPE", 10_000),
        (5503, "T5_CAPEITEM_FW_THETFORD_BP", 30_000),
        (5504, "T1_FACTION_SWAMP_TOKEN_1", 40_000),
    ]:
        await _seed_order(
            market_repo,
            order_id=oid,
            item_id=item_id,
            location_id="0007",
            auction_type="request",
            unit_price=price,
            updated_at=now,
            now=now,
        )

    payload = {
        "item_id": "T5_CAPEITEM_FW_THETFORD",
        "display_name": "T5.0 Плащ Тетфорда",
        "tier": 5,
        "enchant": 0,
        "faction": "thetford",
        "quantity": 3,
        "quality_bucket": "q1_q2",
        "craft_method": "craft_from_base",
        "components": {"T5_CAPE": 1, "T5_CAPEITEM_FW_THETFORD_BP": 1, "T1_FACTION_SWAMP_TOKEN_1": 1},
        "expected_unit_cost": 80_000,
        "expected_unit_sell": 120_000,
        "expected_total_profit": 105_600,
    }

    async with _build_client(db_session) as client:
        # 1. Two teammates each add 3 capes (combined 6 > BM depth 4 -> BOTH drift with shortfall 2!)
        r1 = await client.post("/api/v1/math/run/items", json=payload)
        r2 = await client.post("/api/v1/math/run/items", json=payload)
        assert r1.status_code == 201 and r2.status_code == 201

        run_dup = (await client.get("/api/v1/math/run", params={"include_buy_order_fee": "false"})).json()
        assert run_dup["drifted_count"] == 2
        assert all(item["drift"]["planned_qty"] == 6 for item in run_dup["items"])
        assert all(item["drift"]["shortfall_qty"] == 2 for item in run_dup["items"])

        # 2. Delete second row (now only 3 <= 4, no drift), then spike T5_CAPE to 60k (live cost 130k > net 115.2k -> drift!)
        await client.delete(f"/api/v1/math/run/items/{r2.json()['id']}")
        run_ok = (await client.get("/api/v1/math/run", params={"include_buy_order_fee": "false"})).json()
        assert run_ok["drifted_count"] == 0

        await _seed_order(
            market_repo,
            order_id=5502,
            item_id="T5_CAPE",
            location_id="0007",
            auction_type="request",
            unit_price=60_000,
            updated_at=now + timedelta(seconds=10),
            now=now + timedelta(seconds=10),
        )
        run_spike = (await client.get("/api/v1/math/run", params={"include_buy_order_fee": "false"})).json()
        assert run_spike["drifted_count"] == 1
        assert run_spike["items"][0]["drift"]["current_profitable_qty"] == 0
        assert run_spike["items"][0]["drift"]["reason"] == "no_profitable_bm_orders"
