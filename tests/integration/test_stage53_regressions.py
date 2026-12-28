import asyncio
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from pydantic import ValidationError as PydanticValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.normalization import NormalizedMarketHistory, NormalizedMarketOrder
from app.db.models.market import MarketHistory, MarketOrder
from app.infra.nats_bus import NullEventBus
from app.main import create_app
from app.repositories.market_repo import MarketRepository
from app.schemas.aodp import RawMarketHistoryEntry, RawMarketHistoryPayload, RawMarketOrderPayload
from app.workers.nats_ingestor import NatsIngestorWorker
from app.workers.order_watcher import OrderWatcherWorker
from tests.conftest import FakeEventBus

pytestmark = pytest.mark.integration


def test_prod_settings_reject_placeholders_and_allow_ingest_secrets_only() -> None:
    # INGEST_SECRETS alone satisfies validation without INGEST_SECRET.
    cfg = Settings(
        _env_file=None,  # type: ignore[call-arg]
        ENV="prod",
        DATABASE_URL="postgresql+asyncpg://postgres:StrongPass123!@postgres:5432/albion_db",
        INGEST_SECRET="",
        INGEST_SECRETS="pc1:super-strong-random-token-123456,pc2:another-strong-random-token-7890",
        JWT_SECRET_KEY="p" * 48,
    )
    assert set(cfg.resolved_ingest_secrets().keys()) == {"pc1", "pc2"}

    # Placeholder INGEST_SECRET forbidden in prod.
    with pytest.raises(PydanticValidationError):
        Settings(
            _env_file=None,  # type: ignore[call-arg]
            ENV="prod",
            DATABASE_URL="postgresql+asyncpg://postgres:StrongPass123!@postgres:5432/albion_db",
            INGEST_SECRET="change-me-to-a-long-random-secret-at-least-32-chars",
            JWT_SECRET_KEY="p" * 48,
        )

    # Default postgrespassword forbidden in prod.
    with pytest.raises(PydanticValidationError):
        Settings(
            _env_file=None,  # type: ignore[call-arg]
            ENV="prod",
            DATABASE_URL="postgresql+asyncpg://postgres:postgrespassword@postgres:5432/albion_db",
            INGEST_SECRET="super-strong-random-token-123456",
            JWT_SECRET_KEY="p" * 48,
        )


async def test_health_ready_checks_nats_in_prod_and_ingest_handles_recursion_error() -> None:
    app = create_app(event_bus=NullEventBus(), env="prod")
    app.state.event_bus = NullEventBus()
    app.state.env = "prod"

    async def _fake_ping_ok() -> None:
        return None

    with patch("app.services.ingest_service.IngestService.ping_db", side_effect=_fake_ping_ok):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            ready = await client.get("/health/ready")
            assert ready.status_code == 503

            # RecursionError inside JSON decoding must return 400 (never 500).
            from app.core.config import settings

            secret = next(iter(settings.resolved_ingest_secrets().values()))
            with patch("app.api.ingest.json.loads", side_effect=RecursionError("max recursion depth")):
                res = await client.post(
                    f"/{secret}/marketorders.ingest",
                    content=b"{}",
                    headers={"content-type": "application/json"},
                )
            assert res.status_code == 400


async def test_batched_ttl_cleanup_and_fast_status_stats(db_session: AsyncSession) -> None:
    now = datetime(2026, 12, 22, 12, 0, tzinfo=UTC)
    repo = MarketRepository(db_session)

    # Seed expired + fresh orders and verify small-batch delete loop handles multiple iterations.
    orders = [
        NormalizedMarketOrder(
            order_id=8000 + i,
            item_id="T4_RUNE",
            location_id="0007",
            quality=1,
            auction_type="offer",
            unit_price=100 + i,
            amount=1,
            expires_at=(now - timedelta(minutes=5)) if i < 5 else (now + timedelta(days=5)),
            source="aodp_nats",
        )
        for i in range(7)
    ]
    await repo.upsert_orders(orders, now=now)
    deleted_orders = await repo.cleanup_stale_orders(ttl_hours=48, now=now, batch_size=2)
    assert deleted_orders == 5
    assert await db_session.get(MarketOrder, 8000) is None
    assert await db_session.get(MarketOrder, 8006) is not None

    # Seed intraday (0, 2) and daily (1) histories.
    old_intraday = NormalizedMarketHistory(
        item_id="T4_RUNE",
        location_id="0007",
        quality=1,
        timescale=0,
        bucket_timestamp=now - timedelta(days=20),
        item_count=1,
        avg_price=100,
        source="aodp_nats",
    )
    old_daily = NormalizedMarketHistory(
        item_id="T4_RUNE",
        location_id="0007",
        quality=1,
        timescale=1,
        bucket_timestamp=now - timedelta(days=70),
        item_count=1,
        avg_price=100,
        source="aodp_nats",
    )
    keep_daily = NormalizedMarketHistory(
        item_id="T4_RUNE",
        location_id="0007",
        quality=1,
        timescale=1,
        bucket_timestamp=now - timedelta(days=20),
        item_count=1,
        avg_price=100,
        source="aodp_nats",
    )
    old_other_ts = NormalizedMarketHistory(
        item_id="T4_RUNE",
        location_id="0007",
        quality=1,
        timescale=3,
        bucket_timestamp=now - timedelta(days=70),
        item_count=1,
        avg_price=100,
        source="aodp_nats",
    )
    await repo.upsert_histories([old_intraday, old_daily, keep_daily, old_other_ts])
    hist_deleted = await repo.cleanup_stale_histories(intraday_ttl_days=14, daily_ttl_days=60, now=now, batch_size=1)
    assert hist_deleted == 3
    assert await db_session.get(MarketHistory, ("T4_RUNE", "0007", 1, 1, keep_daily.bucket_timestamp)) is not None

    fast = await repo.get_fast_status_stats(now=now)
    assert fast.active_orders >= 2 and fast.latest_order_updated_at is not None

    # High reltuples estimate takes the fast path without running COUNT(*).
    with patch.object(repo, "_reltuples_estimate", return_value=50_000):
        est_fast = await repo.get_fast_status_stats(now=now)
        assert est_fast.total_orders == 50_000 and est_fast.active_orders == 50_000


async def test_ingestor_history_batching_requeue_daily_delay_and_watcher_heartbeat(
    db_session: AsyncSession, fake_event_bus: FakeEventBus, tmp_path: Path
) -> None:
    @asynccontextmanager
    async def session_factory() -> Any:
        yield db_session

    aodp_mock = AsyncMock()
    aodp_mock.is_connected = True
    hb_path = tmp_path / "healthy"

    worker = NatsIngestorWorker(
        session_factory=session_factory,  # type: ignore[arg-type]
        event_bus=fake_event_bus,
        aodp_client=aodp_mock,
        history_batch_size=2,
        publish_history_events=False,
        daily_cleanup_initial_delay_seconds=0.05,
        daily_cleanup_interval_seconds=60.0,
        heartbeat_path=hb_path,
    )

    hist = RawMarketHistoryPayload(
        AlbionId=10,
        AlbionIdString="T4_RUNE",
        LocationId="0007",
        QualityLevel=1,
        Timescale=0,
        MarketHistories=[RawMarketHistoryEntry(ItemAmount=1, SilverAmount=100, Timestamp=639334728000000000)],
    )
    await worker.handle_history(hist)
    assert len(worker._history_buffer) == 1  # buffered until threshold
    await worker.handle_history(hist.model_copy(update={"LocationId": "1002"}))
    assert len(worker._history_buffer) == 0  # flushed as batch of 2
    assert fake_event_bus.published == []  # publish_history_events=False

    # Order batch failure re-queues failed batch into buffer.
    order = RawMarketOrderPayload(
        Id=9100,
        ItemTypeId="T4_RUNE",
        LocationId="0007",
        QualityLevel=1,
        UnitPriceSilver=100,
        Amount=1,
        AuctionType="offer",
        Expires="2027-01-20T12:00:00",
    )
    with patch("app.services.ingest_service.IngestService.ingest_orders", side_effect=RuntimeError("db blip")):
        with pytest.raises(RuntimeError):
            await worker._persist_order_batch([order])
    assert len(worker._order_buffer) == 1

    # Shutdown closes event_bus even if final flush fails.
    stop_evt = asyncio.Event()
    close_spy = AsyncMock()
    fake_event_bus.close = close_spy  # type: ignore[method-assign]
    with patch.object(worker, "flush_pending_orders", side_effect=RuntimeError("flush boom")):
        stop_evt.set()
        await worker.run(stop_evt)
    assert close_spy.await_count == 1
    assert hb_path.exists()

    # OrderWatcherWorker touches heartbeat on startup and runs periodic refresh cleanly.
    w_hb = tmp_path / "watcher_healthy"
    watcher = OrderWatcherWorker(
        session_factory=session_factory,  # type: ignore[arg-type]
        event_bus=FakeEventBus(),
        cache_refresh_interval_seconds=0.05,
        heartbeat_path=w_hb,
    )
    w_stop = asyncio.Event()
    task = asyncio.create_task(watcher.run(w_stop))
    await asyncio.sleep(0.12)
    w_stop.set()
    await task
    assert w_hb.exists()
