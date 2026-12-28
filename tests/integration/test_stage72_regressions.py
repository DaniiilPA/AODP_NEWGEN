"""Stage 7.2 integration regressions: PriceResolver cascade, AODP isolation, Craft Run drift, and /api/v1/math/*."""

from __future__ import annotations

import uuid
from collections.abc import AsyncGenerator, Sequence
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies import get_current_user, verify_csrf
from app.core.catalog_parser import CatalogItemRecord
from app.core.math_engine.types import CraftRecipeSpec, IngredientNeed
from app.core.normalization import NormalizedMarketHistory, NormalizedMarketOrder
from app.db.models.auth import User
from app.db.models.market import MarketOrder
from app.db.session import get_db_session
from app.infra.aodp_rest_client import AodpPriceEntry
from app.infra.nats_bus import NullEventBus
from app.main import create_app
from app.repositories.catalog_repo import CatalogRepository
from app.repositories.market_repo import MarketRepository
from app.repositories.math_repo import MathRepository
from app.repositories.tracking_repo import TrackingRepository
from app.schemas.tracking import TrackedOrderCreate
from app.services.math_service import AodpCooldownTracker

pytestmark = pytest.mark.integration


class FakeAodpRestClient:
    """Deterministic fake AODP REST client with call counter and zero network I/O."""

    def __init__(self, entries_by_item: dict[str, list[AodpPriceEntry]]) -> None:
        self._entries_by_item = entries_by_item
        self.calls: list[list[str]] = []

    async def fetch_prices(
        self,
        item_ids: Sequence[str],
        *,
        location_ids: Sequence[str],
        qualities: Sequence[int] = (1,),
    ) -> list[AodpPriceEntry]:
        self.calls.append(list(item_ids))
        allowed_locs = set(location_ids)
        allowed_quals = set(qualities)
        out: list[AodpPriceEntry] = []
        for item_id in item_ids:
            for entry in self._entries_by_item.get(item_id, []):
                if entry.location_id in allowed_locs and entry.quality in allowed_quals:
                    out.append(entry)
        return out


def _build_client(
    db_session: AsyncSession,
    aodp_client: FakeAodpRestClient,
) -> httpx.AsyncClient:
    app = create_app(event_bus=NullEventBus(), aodp_client=aodp_client, env="dev")
    app.state.aodp_rest_client = aodp_client
    app.state.aodp_cooldown_tracker = AodpCooldownTracker()

    async def _override_db() -> AsyncGenerator[AsyncSession, None]:
        yield db_session

    fake_user = User(
        id=uuid.uuid4(),
        username="test_math_user",
        display_name="Test Math User",
        password_hash="scrypt$n=16384,r=8,p=1$00$00",
        role="admin",
        is_active=True,
    )
    app.dependency_overrides[get_db_session] = _override_db
    app.dependency_overrides[get_current_user] = lambda: fake_user
    app.dependency_overrides[verify_csrf] = lambda: None
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


async def _seed_market_order(
    market_repo: MarketRepository,
    *,
    order_id: int,
    item_id: str,
    location_id: str,
    auction_type: str,
    unit_price: int,
    amount: int = 10,
    quality: int = 1,
    source: str = "my_client",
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
        now=now,
    )


async def test_price_cascade_aodp_isolation_cooldown_and_ttl_cleanup(db_session: AsyncSession) -> None:
    now = datetime.now(UTC)
    market_repo = MarketRepository(db_session)
    math_repo = MathRepository(db_session)
    tracking_repo = TrackingRepository(db_session)

    # T5_CAPE in Postgres (2 cities Q1) PLUS a high-priced Q5 Masterpiece buy order
    # that must NEVER hijack Q1 base cape procurement cost!
    await _seed_market_order(
        market_repo,
        order_id=101,
        item_id="T5_CAPE",
        location_id="0007",
        auction_type="request",
        unit_price=10_000,
        now=now,
    )
    await _seed_market_order(
        market_repo,
        order_id=105,
        item_id="T5_CAPE",
        location_id="0007",
        auction_type="request",
        unit_price=500_000,
        quality=5,
        now=now,
    )
    await _seed_market_order(
        market_repo,
        order_id=102,
        item_id="T5_CAPE",
        location_id="0007",
        auction_type="offer",
        unit_price=14_000,
        now=now,
    )
    await _seed_market_order(
        market_repo,
        order_id=103,
        item_id="T5_CAPE",
        location_id="1002",
        auction_type="request",
        unit_price=11_000,
        now=now,
    )
    await _seed_market_order(
        market_repo,
        order_id=104,
        item_id="T5_CAPE",
        location_id="1002",
        auction_type="offer",
        unit_price=14_500,
        now=now,
    )

    # Active tracked BUY order for T1_FACTION_SWAMP_TOKEN_1 (for use_my_buy_orders=True)
    await tracking_repo.create(
        TrackedOrderCreate(
            item_id="T1_FACTION_SWAMP_TOKEN_1",
            location_id="0007",
            quality=1,
            auction_type="request",
            my_price=38_000,
        ),
        location_id="0007",
    )

    # BM buy orders for T5_CAPEITEM_FW_THETFORD (Q1 + Q3)
    await _seed_market_order(
        market_repo,
        order_id=201,
        item_id="T5_CAPEITEM_FW_THETFORD",
        location_id="3003",
        auction_type="request",
        unit_price=120_000,
        amount=3,
        quality=1,
        source="my_client",
        now=now,
    )
    await _seed_market_order(
        market_repo,
        order_id=202,
        item_id="T5_CAPEITEM_FW_THETFORD",
        location_id="3003",
        auction_type="request",
        unit_price=135_000,
        amount=2,
        quality=3,
        source="my_client",
        now=now,
    )
    await market_repo.upsert_histories(
        [
            NormalizedMarketHistory(
                item_id="T5_CAPEITEM_FW_THETFORD",
                location_id="3003",
                quality=1,
                timescale=1,
                bucket_timestamp=now - timedelta(days=1),
                item_count=70,
                avg_price=115_000,
                source="aodp_nats",
            )
        ]
    )

    # AODP REST fallback returns crest price ONLY (T5_CAPEITEM_FW_THETFORD_BP)
    fake_aodp = FakeAodpRestClient(
        {
            "T5_CAPEITEM_FW_THETFORD_BP": [
                AodpPriceEntry(
                    item_id="T5_CAPEITEM_FW_THETFORD_BP",
                    location_id="0007",
                    quality=1,
                    sell_price_min=35_000,
                    sell_price_min_at=now,
                    buy_price_max=25_000,
                    buy_price_max_at=now,
                )
            ]
        }
    )

    orders_before = int((await db_session.execute(select(func.count()).select_from(MarketOrder))).scalar_one())

    async with _build_client(db_session, fake_aodp) as client:
        # 1. Refresh crest from AODP -> stored in aodp_price_snapshots, NEVER market_orders
        r_ref1 = await client.post(
            "/api/v1/math/refresh-aodp",
            json={"item_ids": ["T5_CAPEITEM_FW_THETFORD_BP"]},
        )
        assert r_ref1.status_code == 200
        d1 = r_ref1.json()
        assert d1["fetched_item_count"] == 1
        assert d1["snapshots_upserted"] == 1
        assert d1["skipped_cooldown_count"] == 0

        orders_after = int((await db_session.execute(select(func.count()).select_from(MarketOrder))).scalar_one())
        assert orders_after == orders_before  # Strict isolation!

        # 2. Immediate repeat hits cooldown -> 0 fetches, skipped=1
        r_ref2 = await client.post(
            "/api/v1/math/refresh-aodp",
            json={"item_ids": ["T5_CAPEITEM_FW_THETFORD_BP"]},
        )
        assert r_ref2.status_code == 200
        assert r_ref2.json()["fetched_item_count"] == 0
        assert r_ref2.json()["skipped_cooldown_count"] == 1
        assert len(fake_aodp.calls) == 1

        # 3. Query capes-bm for thetford T5 with use_my_buy_orders=true
        r_capes = await client.get(
            "/api/v1/math/capes-bm",
            params={"tiers": "5", "factions": "thetford", "use_my_buy_orders": "true"},
        )
        assert r_capes.status_code == 200
        body = r_capes.json()
        row0 = next(r for r in body["rows"] if r["item_id"] == "T5_CAPEITEM_FW_THETFORD")
        assert row0["bm_freshness"] == "fresh"
        assert row0["bm_daily_volume"] == 35  # 70 // 2 observed days (yesterday..today)
        assert row0["q1_q2"]["profitable_qty"] == 3
        assert row0["q3_q4"]["profitable_qty"] == 2
        sources = {c["item_id"]: c["source"] for c in row0["components"]}
        assert sources["T5_CAPE"] == "postgres"
        assert sources["T5_CAPEITEM_FW_THETFORD_BP"] == "aodp_snapshot"
        assert sources["T1_FACTION_SWAMP_TOKEN_1"] == "my_buy_order"
        # Confirm Q5 500k Masterpiece buy order did NOT hijack Q1 T5_CAPE average (10_500)
        cape_comp = next(c for c in row0["components"] if c["item_id"] == "T5_CAPE")
        assert cape_comp["unit_price"] == 10_500

        # 4. Manual override beats everything (Tier 0)
        r_ov = await client.put(
            "/api/v1/math/overrides",
            json={"item_id": "T5_CAPE", "unit_price": 8_000, "note": "Manual cheap buy"},
        )
        assert r_ov.status_code == 200
        r_capes2 = await client.get(
            "/api/v1/math/capes-bm",
            params={"tiers": "5", "factions": "thetford", "use_my_buy_orders": "true"},
        )
        row0_after = next(r for r in r_capes2.json()["rows"] if r["item_id"] == "T5_CAPEITEM_FW_THETFORD")
        comp_cape = next(c for c in row0_after["components"] if c["item_id"] == "T5_CAPE")
        assert comp_cape["source"] == "override"
        assert comp_cape["unit_price"] == 8_000

        # Delete override works cleanly
        r_del_ov = await client.delete("/api/v1/math/overrides", params={"item_id": "T5_CAPE"})
        assert r_del_ov.status_code == 204

    # 5. TTL cleanup purges expired aodp_price_snapshots
    deleted = await math_repo.cleanup_stale_aodp_snapshots(ttl_days=7, now=now + timedelta(days=8))
    assert deleted == 1


async def test_live_craft_run_shopping_list_and_bm_drift_detection(db_session: AsyncSession) -> None:
    now = datetime.now(UTC)
    market_repo = MarketRepository(db_session)
    catalog_repo = CatalogRepository(db_session)
    await catalog_repo.upsert_items(
        [
            CatalogItemRecord("T5_CAPE", 10, "Expert's Cape", "Плащ знатока", 5, 0, "CAPE"),
            CatalogItemRecord("T5_CAPEITEM_FW_THETFORD_BP", 11, "Thetford Crest", "Герб Тетфорда", 5, 0, "CAPEITEM"),
        ]
    )

    # Seed component buy prices + live BM depth of only 2 profitable units
    await _seed_market_order(
        market_repo,
        order_id=301,
        item_id="T5_CAPE",
        location_id="0007",
        auction_type="request",
        unit_price=10_000,
        now=now,
    )
    await _seed_market_order(
        market_repo,
        order_id=302,
        item_id="T5_CAPEITEM_FW_THETFORD",
        location_id="3003",
        auction_type="request",
        unit_price=120_000,
        amount=2,
        quality=1,
        now=now,
    )

    async with _build_client(db_session, FakeAodpRestClient({})) as client:
        # Plan 5 capes (while BM only has 2 profitable left -> drift!)
        r_add = await client.post(
            "/api/v1/math/run/items",
            json={
                "item_id": "T5_CAPEITEM_FW_THETFORD",
                "display_name": "T5.0 Плащ Тетфорда",
                "tier": 5,
                "enchant": 0,
                "faction": "thetford",
                "quantity": 5,
                "quality_bucket": "q1_q2",
                "craft_method": "craft_from_base",
                "components": {"T5_CAPE": 1, "T5_CAPEITEM_FW_THETFORD_BP": 1},
                "expected_unit_cost": 80_000,
                "expected_unit_sell": 120_000,
                "expected_total_profit": 176_000,
            },
        )
        assert r_add.status_code == 201
        run_item_id = r_add.json()["id"]

        r_run = await client.get("/api/v1/math/run")
        assert r_run.status_code == 200
        run_data = r_run.json()
        assert run_data["total_quantity"] == 5
        assert run_data["uncrafted_quantity"] == 5
        assert run_data["drifted_count"] == 1
        assert run_data["items"][0]["drift"]["is_drifted"] is True
        assert run_data["items"][0]["drift"]["shortfall_qty"] == 3
        shopping_by_id = {s["item_id"]: s for s in run_data["shopping_list"]}
        assert shopping_by_id["T5_CAPE"]["quantity"] == 5
        assert shopping_by_id["T5_CAPE"]["display_name_ru"] == "Плащ знатока"
        assert shopping_by_id["T5_CAPEITEM_FW_THETFORD_BP"]["source"] == "needs_input"

        # Mark crafted -> uncrafted_quantity drops to 0, drifted_count drops to 0
        r_patch = await client.patch(
            f"/api/v1/math/run/items/{run_item_id}",
            json={"is_crafted": True},
        )
        assert r_patch.status_code == 200
        assert r_patch.json()["is_crafted"] is True

        r_run2 = await client.get("/api/v1/math/run")
        assert r_run2.json()["uncrafted_quantity"] == 0
        assert r_run2.json()["drifted_count"] == 0
        assert r_run2.json()["shopping_list"] == []

        # Clear craft run
        r_clear = await client.delete("/api/v1/math/run")
        assert r_clear.status_code == 204
        assert (await client.get("/api/v1/math/run")).json()["items"] == []


async def test_cooking_enchant_and_item_search_endpoints(db_session: AsyncSession) -> None:
    now = datetime.now(UTC)
    market_repo = MarketRepository(db_session)
    math_repo = MathRepository(db_session)
    catalog_repo = CatalogRepository(db_session)

    await catalog_repo.upsert_items(
        [
            CatalogItemRecord(
                "T7_MEAL_OMELETTE_AVALON@2", 100, "Avalonian Pork Omelette", "Авалонский омлет", 7, 2, "MEAL"
            ),
            CatalogItemRecord("T6_ARMOR_PLATE_HELL", 101, "Master's Demon Armor", "Демоническая броня", 6, 0, "ARMOR"),
        ]
    )
    await math_repo.upsert_recipes(
        [
            CraftRecipeSpec(
                item_id="T7_MEAL_OMELETTE_AVALON@2",
                category="food",
                tier=7,
                enchant=2,
                amount_crafted=10,
                crafting_focus=1065,
                item_value=1080,
                ingredients=(
                    IngredientNeed("T8_MILK", 36, returnable=True),
                    IngredientNeed("T7_MEAT", 72, returnable=True),
                    IngredientNeed("T5_EGG", 18, returnable=True),
                    IngredientNeed("T1_FISHSAUCE_LEVEL2", 90, returnable=True),
                    IngredientNeed("QUESTITEM_TOKEN_AVALON", 90, returnable=False),
                ),
            )
        ]
    )

    # Seed cooking ingredients & sell price + enchanting mats
    orders_to_seed = [
        (401, "T1_FISHCHOPS", "0007", "request", 220),
        (402, "T1_SEAWEED", "0007", "request", 400),
        (403, "T8_MILK", "0007", "request", 400),
        (404, "T7_MEAT", "0007", "request", 500),
        (405, "T5_EGG", "0007", "request", 300),
        (406, "QUESTITEM_TOKEN_AVALON", "0007", "request", 3000),
        (407, "T7_MEAL_OMELETTE_AVALON@2", "3005", "offer", 130_000),
        (408, "T6_RUNE", "0007", "request", 100),
        (409, "T6_SOUL", "0007", "request", 250),
        (410, "T6_RELIC", "0007", "request", 1000),
        (411, "T6_ARMOR_PLATE_HELL", "0007", "offer", 100_000),
        (412, "T6_ARMOR_PLATE_HELL@1", "0007", "offer", 145_000),
    ]
    for oid, item_id, loc, side, price in orders_to_seed:
        await _seed_market_order(
            market_repo, order_id=oid, item_id=item_id, location_id=loc, auction_type=side, unit_price=price, now=now
        )

    async with _build_client(db_session, FakeAodpRestClient({})) as client:
        r_cook = await client.get(
            "/api/v1/math/cooking",
            params={"rrr_pct": "47.9", "fillet_delta": "20", "include_buy_order_fee": "false"},
        )
        assert r_cook.status_code == 200
        cook = r_cook.json()
        assert cook["fillet_analysis"]["chosen_fillet_price"] == "240.00"
        assert len(cook["sauces"]) == 3
        assert len(cook["dishes"]) == 1
        om = cook["dishes"][0]
        assert om["is_pinned"] is True
        assert om["best_sell_location_id"] == "3005"
        assert om["profit_per_batch"] > 0
        assert float(om["silver_per_focus"]) > 0
        # Crafted fish sauce ingredient shows Craft Sauce source instead of needs_input
        sauce_ing = next(i for i in om["ingredients"] if i["item_id"] == "T1_FISHSAUCE_LEVEL2")
        assert sauce_ing["source"] != "needs_input"
        assert sauce_ing["location_name"] == "Craft Sauce"
        assert sauce_ing["unit_price"] is not None and sauce_ing["unit_price"] > 0

        # Enchanting auto-detects 192 slot for T6_ARMOR_PLATE_HELL
        r_ench = await client.get(
            "/api/v1/math/enchant",
            params={"tier": 6, "item_id": "T6_ARMOR_PLATE_HELL", "include_buy_order_fee": "false"},
        )
        assert r_ench.status_code == 200
        ench = r_ench.json()
        assert ench["artifact_count"] == 192
        assert ench["steps"][0]["materials_cost"] == 19_200
        assert ench["steps"][0]["total_cost"] == 119_200

        # Item search returns auto-detected enchant_slot
        r_search = await client.get("/api/v1/math/items/search", params={"q": "демоническая"})
        assert r_search.status_code == 200
        hits = r_search.json()
        assert len(hits) == 1
        assert hits[0]["unique_name"] == "T6_ARMOR_PLATE_HELL"
        assert hits[0]["enchant_slot"] == 192
