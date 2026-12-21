from collections.abc import AsyncGenerator
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models.catalog import Item, Location
from app.db.models.market import GoldPrice, MarketHistory, MarketOrder
from app.db.session import get_db_session
from app.main import create_app
from tests.conftest import FakeEventBus

pytestmark = pytest.mark.integration


async def _make_client(db_session: AsyncSession, fake_event_bus: FakeEventBus) -> httpx.AsyncClient:
    app = create_app(event_bus=fake_event_bus)

    async def _override_session() -> AsyncGenerator[AsyncSession, None]:
        yield db_session

    app.dependency_overrides[get_db_session] = _override_session
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


async def test_market_orderbook_filters_expired_and_computes_spread(
    db_session: AsyncSession, fake_event_bus: FakeEventBus
) -> None:
    now = datetime.now(UTC)
    future = now + timedelta(days=7)
    past = now - timedelta(hours=1)

    db_session.add_all(
        [
            MarketOrder(
                order_id=101,
                item_id="T5_RELIC",
                location_id="0007",
                quality=1,
                auction_type="offer",
                unit_price=1500,
                amount=10,
                expires_at=future,
                source="aodp_nats",
            ),
            MarketOrder(
                order_id=102,
                item_id="T5_RELIC",
                location_id="0007",
                quality=1,
                auction_type="offer",
                unit_price=1200,
                amount=5,
                expires_at=future,
                source="my_client",
            ),
            MarketOrder(
                order_id=103,
                item_id="T5_RELIC",
                location_id="0007",
                quality=1,
                auction_type="offer",
                unit_price=900,  # expired — must be excluded
                amount=1,
                expires_at=past,
                source="aodp_nats",
            ),
            MarketOrder(
                order_id=201,
                item_id="T5_RELIC",
                location_id="0007",
                quality=1,
                auction_type="request",
                unit_price=1000,
                amount=20,
                expires_at=future,
                source="aodp_nats",
            ),
            MarketOrder(
                order_id=202,
                item_id="T5_RELIC",
                location_id="0007",
                quality=1,
                auction_type="request",
                unit_price=1100,
                amount=3,
                expires_at=future,
                source="my_client",
            ),
            MarketOrder(
                order_id=203,
                item_id="T5_RELIC",
                location_id="0007",
                quality=4,  # filtered out when quality=1
                auction_type="request",
                unit_price=5000,
                amount=1,
                expires_at=future,
                source="my_client",
            ),
        ]
    )
    await db_session.flush()

    async with await _make_client(db_session, fake_event_bus) as client:
        resp = await client.get(
            "/api/v1/market/orderbook",
            params={"item_id": "T5_RELIC", "location_id": "0007", "quality": 1},
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["best_sell"] == 1200
        assert data["best_buy"] == 1100
        assert data["spread"] == 100
        assert [o["unit_price"] for o in data["sell_orders"]] == [1200, 1500]
        assert [o["unit_price"] for o in data["buy_orders"]] == [1100, 1000]
        assert all(o["location_id"] == "0007" for o in data["sell_orders"])


async def test_market_history_timescale_filter_and_stats(
    db_session: AsyncSession, fake_event_bus: FakeEventBus
) -> None:
    ts = datetime(2026, 12, 21, 18, 0, tzinfo=UTC)
    db_session.add(Item(unique_name="T5_RELIC", albion_index=2015, name_en="Expert's Relic"))
    db_session.add(Location(location_id="0007", name="Thetford Market", is_black_market=False))
    db_session.add(GoldPrice(recorded_at=ts, price=7650))
    db_session.add_all(
        [
            MarketHistory(
                item_id="T5_RELIC",
                location_id="0007",
                quality=1,
                timescale=0,
                bucket_timestamp=ts,
                item_count=10,
                avg_price=1200,
                source="my_client",
            ),
            MarketHistory(
                item_id="T5_RELIC",
                location_id="0007",
                quality=1,
                timescale=2,
                bucket_timestamp=ts,
                item_count=60,
                avg_price=1180,
                source="aodp_nats",
            ),
        ]
    )
    await db_session.flush()

    async with await _make_client(db_session, fake_event_bus) as client:
        both = await client.get("/api/v1/market/history", params={"item_id": "T5_RELIC", "location_id": "0007"})
        assert both.status_code == 200
        assert len(both.json()["points"]) == 2

        only_1h = await client.get(
            "/api/v1/market/history",
            params={"item_id": "T5_RELIC", "location_id": "0007", "timescale": 0},
        )
        assert only_1h.status_code == 200
        assert len(only_1h.json()["points"]) == 1
        assert only_1h.json()["points"][0]["avg_price"] == 1200

        # Naive ISO-8601 `since` must be treated as UTC cleanly.
        naive_since = await client.get(
            "/api/v1/market/history",
            params={"item_id": "T5_RELIC", "location_id": "0007", "since": "2026-12-21T18:00:00"},
        )
        assert naive_since.status_code == 200
        assert len(naive_since.json()["points"]) == 2

        # Out-of-range SMALLINT timescale must return 422 instead of DB 500.
        bad_ts = await client.get(
            "/api/v1/market/history",
            params={"item_id": "T5_RELIC", "location_id": "0007", "timescale": 99999},
        )
        assert bad_ts.status_code == 422

        # Empty orderbook returns None for top-of-book and spread.
        empty_book = await client.get(
            "/api/v1/market/orderbook",
            params={"item_id": "NON_EXISTENT_ITEM", "location_id": "0007"},
        )
        assert empty_book.status_code == 200
        eb = empty_book.json()
        assert eb["best_sell"] is None and eb["best_buy"] is None and eb["spread"] is None

        stats = await client.get("/api/v1/market/stats")
        assert stats.status_code == 200
        s = stats.json()
        assert s["catalog_items"] >= 1
        assert s["catalog_locations"] >= 1
        assert s["history_buckets"] >= 2
        assert s["latest_gold_price"] == 7650
