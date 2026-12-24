import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.normalization import NormalizedMarketOrder
from app.db.models.market import MarketOrder
from app.repositories.catalog_repo import CatalogRepository
from app.repositories.market_repo import MarketRepository
from app.schemas.aodp import RawMarketHistoryPayload, RawMarketOrderPayload
from app.schemas.events import SUBJECT_ORDER_UPSERTED
from app.services.ingest_service import IngestService
from tests.conftest import FakeEventBus

pytestmark = pytest.mark.integration

FIXTURES_DIR = Path(__file__).resolve().parents[1] / "fixtures"


async def test_nats_ingestion_upsert_idempotency_and_ttl_cleanup(
    db_session: AsyncSession, fake_event_bus: FakeEventBus
) -> None:
    market_repo = MarketRepository(db_session)
    service = IngestService(market_repo, CatalogRepository(db_session), fake_event_bus)

    now = datetime(2026, 12, 21, 20, 0, tzinfo=UTC)
    raw_orders = [
        RawMarketOrderPayload.model_validate(item)
        for item in json.loads((FIXTURES_DIR / "nats_marketorders_deduped.json").read_text(encoding="utf-8"))
    ]
    stats1, persisted1 = await service.ingest_orders(raw_orders, source="aodp_nats", now=now)
    await service.publish_orders(persisted1)

    assert stats1.received == 3
    assert stats1.accepted == 3
    assert len(fake_event_bus.published) == 3
    assert all(subj == SUBJECT_ORDER_UPSERTED for subj, _ in fake_event_bus.published)

    # Re-ingesting the same order_id with updated price must update in place.
    updated_order = raw_orders[0].model_copy(update={"UnitPriceSilver": 125})
    stats2, _ = await service.ingest_orders([updated_order], source="aodp_nats", now=now)
    assert stats2.accepted == 1
    row = await db_session.get(MarketOrder, updated_order.Id)
    assert row is not None
    assert row.unit_price == 125

    # Insert an already-expired order and verify TTL cleanup removes only expired/stale orders.
    expired = NormalizedMarketOrder(
        order_id=987654321,
        item_id="T4_EXPIRED",
        location_id="0007",
        quality=1,
        auction_type="offer",
        unit_price=500,
        amount=1,
        expires_at=now - timedelta(minutes=5),
        source="aodp_nats",
    )
    await market_repo.upsert_orders([expired])
    deleted = await service.cleanup_stale_orders(ttl_hours=48, now=now)
    assert deleted == 1
    assert await db_session.get(MarketOrder, 987654321) is None
    assert await db_session.get(MarketOrder, updated_order.Id) is not None

    # Ingest live NATS market history fixture without requiring catalog pre-seed.
    raw_histories = [
        RawMarketHistoryPayload.model_validate(item)
        for item in json.loads((FIXTURES_DIR / "nats_markethistories_deduped.json").read_text(encoding="utf-8"))
    ]
    h_stats, h_persisted = await service.ingest_histories(raw_histories[:1], source="aodp_nats", now=now)
    assert h_stats.accepted == len(h_persisted) > 0

    # Verify Timescale=0 (1h) and Timescale=2 (6h) coexist on the exact same bucket_timestamp.
    same_ts_payload_1h = RawMarketHistoryPayload(
        AlbionId=raw_histories[0].AlbionId,
        AlbionIdString="T4_BUTTER",
        LocationId=2004,
        QualityLevel=1,
        Timescale=0,
        MarketHistories=[raw_histories[0].MarketHistories[0]],
    )
    same_ts_payload_6h = same_ts_payload_1h.model_copy(update={"Timescale": 2})
    h1, _ = await service.ingest_histories([same_ts_payload_1h], source="aodp_nats", now=now)
    h6, _ = await service.ingest_histories([same_ts_payload_6h], source="aodp_nats", now=now)
    assert h1.accepted == 1 and h6.accepted == 1

    # Verify stale cleanup via updated_at < cutoff removes stale non-expired order.
    stale_order = NormalizedMarketOrder(
        order_id=987654322,
        item_id="T4_STALE",
        location_id="0007",
        quality=1,
        auction_type="offer",
        unit_price=500,
        amount=1,
        expires_at=now + timedelta(days=30),
        source="aodp_nats",
    )
    await market_repo.upsert_orders([stale_order])
    future_now = datetime.now(UTC) + timedelta(hours=72)
    stale_deleted = await service.cleanup_stale_orders(ttl_hours=48, now=future_now)
    assert stale_deleted >= 1
    assert await db_session.get(MarketOrder, 987654322) is None
