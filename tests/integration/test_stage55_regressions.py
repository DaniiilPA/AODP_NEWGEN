"""Stage 5.5 regression tests for 1GB VPS startup, SSD retention, and live -i compatibility."""

from __future__ import annotations

import json
from collections.abc import AsyncGenerator
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies import get_event_bus
from app.core.config import settings
from app.core.normalization import NormalizedMarketHistory, NormalizedMarketOrder
from app.db.models.market import MarketHistory, MarketOrder
from app.db.session import get_db_session
from app.infra.dumps_fetcher import DumpsFetcher
from app.main import create_app
from app.repositories.catalog_repo import CatalogRepository
from app.repositories.market_repo import MarketRepository
from app.repositories.tracking_repo import TrackingRepository
from app.schemas.aodp import RawMarketHistoryEntry, RawMarketHistoryPayload
from app.services.ingest_service import IngestService
from tests.conftest import FakeEventBus

pytestmark = pytest.mark.integration

_DOTNET_EPOCH = datetime(1, 1, 1, tzinfo=UTC)


def _to_ticks(dt: datetime) -> int:
    delta = dt.astimezone(UTC) - _DOTNET_EPOCH
    return (delta.days * 86_400_000_000 + delta.seconds * 1_000_000 + delta.microseconds) * 10


async def _make_client(db_session: AsyncSession, fake_event_bus: FakeEventBus) -> httpx.AsyncClient:
    app = create_app(event_bus=fake_event_bus)

    async def _override_session() -> AsyncGenerator[AsyncSession, None]:
        yield db_session

    app.dependency_overrides[get_db_session] = _override_session
    app.dependency_overrides[get_event_bus] = lambda: fake_event_bus
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


async def test_live_http_ingest_relaxed_schemas_record_heartbeat(
    db_session: AsyncSession,
    fake_event_bus: FakeEventBus,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    token = "stage55-client-token-at-least-16-chars"
    monkeypatch.setattr(settings, "INGEST_SECRETS", f"pc1:{token}")
    future_exp = (datetime.now(UTC) + timedelta(days=5)).isoformat()

    async with await _make_client(db_session, fake_event_bus) as client:
        # 1 bad row (QualityLevel=0, empty AuctionType) MUST NOT reject the valid row with 422.
        r_orders = await client.post(
            f"/{token}/marketorders.ingest",
            json={
                "Orders": [
                    {
                        "Id": 55001,
                        "ItemTypeId": "T4_RUNE",
                        "LocationId": "3008",
                        "QualityLevel": 0,
                        "UnitPriceSilver": 10_000,
                        "Amount": 1,
                        "AuctionType": "",
                        "Expires": future_exp,
                    },
                    {
                        "Id": 55002,
                        "ItemTypeId": "T4_RUNE",
                        "LocationId": "3008",
                        "QualityLevel": 1,
                        "UnitPriceSilver": 5_000_000,
                        "Amount": 3,
                        "AuctionType": "request",
                        "Expires": future_exp,
                    },
                ]
            },
        )
        assert r_orders.status_code == 200
        assert r_orders.json()["accepted"] == 1
        assert r_orders.json()["skipped"] == 1
        assert await db_session.get(MarketOrder, 55002) is not None

        # History with QualityLevel=0 ("All") returns 200 skipped=1 instead of 422.
        r_hist = await client.post(
            f"/{token}/markethistories.ingest",
            json={
                "AlbionId": 10,
                "LocationId": "3008",
                "QualityLevel": 0,
                "Timescale": 0,
                "MarketHistories": [{"ItemAmount": 5, "SilverAmount": 50_000, "Timestamp": 639334728000000000}],
            },
        )
        assert r_hist.status_code == 200
        assert r_hist.json()["accepted"] == 0
        assert r_hist.json()["skipped"] == 1

        # Gold payload with null Prices/Timestamps returns 200 accepted=0.
        r_gold = await client.post(
            f"/{token}/goldprices.ingest",
            json={"Prices": None, "Timestamps": None},
        )
        assert r_gold.status_code == 200
        assert r_gold.json()["accepted"] == 0

    heartbeats = {h.client_label: h for h in await TrackingRepository(db_session).list_heartbeats()}
    assert "pc1" in heartbeats and heartbeats["pc1"].total_requests == 3


async def test_ingest_histories_drops_past_ttl_buckets_before_upsert(
    db_session: AsyncSession, fake_event_bus: FakeEventBus
) -> None:
    now = datetime(2026, 12, 24, 12, 0, tzinfo=UTC)
    service = IngestService(MarketRepository(db_session), CatalogRepository(db_session), fake_event_bus)

    fresh_ts = now - timedelta(hours=12)
    old_intraday_ts = now - timedelta(days=10)
    old_daily_ts = now - timedelta(days=20)
    keep_daily_ts = now - timedelta(days=7)

    intraday_payload = RawMarketHistoryPayload(
        AlbionId=101,
        AlbionIdString="T5_SOUL",
        LocationId="3008",
        QualityLevel=1,
        Timescale=2,
        MarketHistories=[
            RawMarketHistoryEntry(ItemAmount=1, SilverAmount=100, Timestamp=_to_ticks(fresh_ts)),
            RawMarketHistoryEntry(ItemAmount=1, SilverAmount=100, Timestamp=_to_ticks(old_intraday_ts)),
        ],
    )
    daily_payload = RawMarketHistoryPayload(
        AlbionId=101,
        AlbionIdString="T5_SOUL",
        LocationId="3008",
        QualityLevel=1,
        Timescale=1,
        MarketHistories=[
            RawMarketHistoryEntry(ItemAmount=1, SilverAmount=200, Timestamp=_to_ticks(keep_daily_ts)),
            RawMarketHistoryEntry(ItemAmount=1, SilverAmount=200, Timestamp=_to_ticks(old_daily_ts)),
        ],
    )
    stats, persisted = await service.ingest_histories(
        [intraday_payload, daily_payload],
        source="aodp_nats",
        now=now,
        intraday_ttl_days=3,
        daily_ttl_days=14,
    )
    assert stats.accepted == 2
    assert len(persisted) == 2
    assert await db_session.get(MarketHistory, ("T5_SOUL", "3008", 1, 2, fresh_ts)) is not None
    assert await db_session.get(MarketHistory, ("T5_SOUL", "3008", 1, 2, old_intraday_ts)) is None
    assert await db_session.get(MarketHistory, ("T5_SOUL", "3008", 1, 1, keep_daily_ts)) is not None
    assert await db_session.get(MarketHistory, ("T5_SOUL", "3008", 1, 1, old_daily_ts)) is None


async def test_single_batch_cleanup_orders_and_histories(db_session: AsyncSession) -> None:
    now = datetime(2026, 12, 24, 12, 0, tzinfo=UTC)
    repo = MarketRepository(db_session)

    orders = [
        NormalizedMarketOrder(
            order_id=55100 + i,
            item_id="T4_RUNE",
            location_id="3008",
            quality=1,
            auction_type="request",
            unit_price=100,
            amount=1,
            expires_at=now + timedelta(days=5),
            source="aodp_nats",
        )
        for i in range(5)
    ]
    await repo.upsert_orders(orders, now=now - timedelta(hours=40))

    d1 = await repo.cleanup_stale_orders(ttl_hours=24, now=now, batch_size=2, single_batch=True)
    d2 = await repo.cleanup_stale_orders(ttl_hours=24, now=now, batch_size=2, single_batch=True)
    d3 = await repo.cleanup_stale_orders(ttl_hours=24, now=now, batch_size=2, single_batch=True)
    assert (d1, d2, d3) == (2, 2, 1)

    histories = [
        NormalizedMarketHistory(
            item_id="T4_RUNE",
            location_id="3008",
            quality=1,
            timescale=0,
            bucket_timestamp=now - timedelta(days=10 + i),
            item_count=1,
            avg_price=100,
            source="aodp_nats",
        )
        for i in range(5)
    ]
    await repo.upsert_histories(histories)

    h1 = await repo.cleanup_stale_histories(
        intraday_ttl_days=3, daily_ttl_days=14, now=now, batch_size=2, single_batch=True
    )
    h2 = await repo.cleanup_stale_histories(
        intraday_ttl_days=3, daily_ttl_days=14, now=now, batch_size=2, single_batch=True
    )
    h3 = await repo.cleanup_stale_histories(
        intraday_ttl_days=3, daily_ttl_days=14, now=now, batch_size=2, single_batch=True
    )
    assert (h1, h2, h3) == (2, 2, 1)


async def test_dumps_fetcher_decodes_from_response_content() -> None:
    payload = [
        {
            "UniqueName": "T4_RUNE",
            "Index": 1,
            "LocalizedNames": {"EN-US": "Rune", "RU-RU": "Руна", "DE-DE": "RuneDE"},
            "LocalizedDescriptions": {"EN-US": "Unused"},
        }
    ]
    raw_bytes = json.dumps(payload).encode("utf-8")

    def _handler(_req: httpx.Request) -> httpx.Response:
        resp = httpx.Response(200, content=raw_bytes)

        def _forbid_json() -> None:
            raise AssertionError("response.json() must not be called")

        resp.json = _forbid_json  # type: ignore[method-assign]
        return resp

    result = await DumpsFetcher(transport=httpx.MockTransport(_handler)).fetch_items_json()
    assert len(result) == 1
    assert result[0]["UniqueName"] == "T4_RUNE"
    assert result[0]["LocalizedNames"] == {"EN-US": "Rune", "RU-RU": "Руна"}
    assert "LocalizedDescriptions" not in result[0]
