from datetime import UTC, datetime

import pytest
from sqlalchemy import inspect
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from app.db.models.catalog import Item, Location
from app.db.models.market import GoldPrice, MarketHistory, MarketOrder
from app.db.models.tracking import TrackedOrder

pytestmark = pytest.mark.integration


async def test_schema_matches_critical_invariants(test_engine: AsyncEngine) -> None:
    async with test_engine.connect() as conn:
        table_names = await conn.run_sync(lambda sync_conn: set(inspect(sync_conn).get_table_names()))
        assert {
            "items",
            "locations",
            "market_orders",
            "market_histories",
            "gold_prices",
            "tracked_orders",
        }.issubset(table_names)

        # market_orders.item_id MUST NOT have a foreign key to items.
        order_fks = await conn.run_sync(lambda sync_conn: inspect(sync_conn).get_foreign_keys("market_orders"))
        assert order_fks == []

        # location_id must be a VARCHAR(64) string column across tables.
        for tbl in ("locations", "market_orders", "market_histories", "tracked_orders"):
            cols = await conn.run_sync(lambda sync_conn, t=tbl: inspect(sync_conn).get_columns(t))
            loc_col = next(c for c in cols if c["name"] == "location_id")
            col_type_str = str(loc_col["type"]).upper()
            assert "VARCHAR" in col_type_str or "CHARACTER VARYING" in col_type_str
            assert getattr(loc_col["type"], "length", None) == 64

        # locations.name must be indexed and NOT unique.
        loc_indexes = await conn.run_sync(lambda sync_conn: inspect(sync_conn).get_indexes("locations"))
        name_idx = next(idx for idx in loc_indexes if idx["name"] == "ix_locations_name")
        assert name_idx["unique"] is False


async def test_market_order_accepts_unknown_item_and_preserves_leading_zero_location(
    db_session: AsyncSession,
) -> None:
    order = MarketOrder(
        order_id=990001,
        item_id="T9_NEW_PATCH_ITEM_NOT_IN_CATALOG",
        location_id="0007",
        quality=1,
        auction_type="request",
        unit_price=150,
        amount=10,
        expires_at=datetime(2027, 1, 20, 12, 0, tzinfo=UTC),
        source="aodp_nats",
    )
    db_session.add(order)
    await db_session.flush()

    loaded = await db_session.get(MarketOrder, 990001)
    assert loaded is not None
    assert loaded.item_id == "T9_NEW_PATCH_ITEM_NOT_IN_CATALOG"
    assert loaded.location_id == "0007"


async def test_check_constraints_reject_invalid_values(db_session: AsyncSession) -> None:
    bad_order = MarketOrder(
        order_id=990002,
        item_id="T4_BAG",
        location_id="0007",
        quality=6,  # invalid quality
        auction_type="request",
        unit_price=100,
        amount=1,
        expires_at=datetime(2027, 1, 20, 12, 0, tzinfo=UTC),
        source="aodp_nats",
    )
    db_session.add(bad_order)
    with pytest.raises(IntegrityError):
        await db_session.flush()
    await db_session.rollback()

    bad_gold = GoldPrice(recorded_at=datetime(2026, 12, 21, 12, 0, tzinfo=UTC), price=0)
    db_session.add(bad_gold)
    with pytest.raises(IntegrityError):
        await db_session.flush()
    await db_session.rollback()

    # Valid rows across remaining tables smoke-check.
    db_session.add(Item(unique_name="T5_RELIC", albion_index=2015, name_en="Expert's Relic"))
    db_session.add(Location(location_id="0007", name="Thetford Market", is_black_market=False))
    db_session.add(
        MarketHistory(
            item_id="T5_RELIC",
            location_id="0007",
            quality=1,
            bucket_timestamp=datetime(2026, 12, 21, 12, 0, tzinfo=UTC),
            item_count=5,
            avg_price=1130,
            source="aodp_nats",
        )
    )
    db_session.add(
        TrackedOrder(
            item_id="T5_RELIC",
            location_id="0007",
            quality=1,
            auction_type="request",
            my_price=1000,
            my_order_id=555555,
        )
    )
    await db_session.flush()


async def test_tracked_orders_partial_unique_my_order_id(db_session: AsyncSession) -> None:
    # Multiple manual tracked orders with NULL my_order_id are allowed.
    db_session.add(TrackedOrder(item_id="T5_RELIC", location_id="0007", auction_type="request", my_price=100))
    db_session.add(TrackedOrder(item_id="T5_RELIC", location_id="0007", auction_type="request", my_price=101))
    await db_session.flush()

    # Duplicate non-NULL my_order_id must be rejected.
    db_session.add(
        TrackedOrder(item_id="T5_RELIC", location_id="0007", auction_type="request", my_price=100, my_order_id=777)
    )
    await db_session.flush()

    db_session.add(
        TrackedOrder(item_id="T5_RELIC", location_id="0007", auction_type="request", my_price=102, my_order_id=777)
    )
    with pytest.raises(IntegrityError):
        await db_session.flush()
    await db_session.rollback()
