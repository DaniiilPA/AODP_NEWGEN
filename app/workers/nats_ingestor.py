"""24/7 background worker consuming public AODP NATS streams and running TTL cleanup."""

from __future__ import annotations

import asyncio
import logging
import signal
import time
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import settings
from app.db.session import dispose_engine, get_session_factory
from app.infra.aodp_nats_client import AodpNatsClient
from app.infra.nats_bus import EventBus, NatsEventBus
from app.repositories.auth_repo import AuthRepository
from app.repositories.catalog_repo import CatalogRepository
from app.repositories.market_repo import MarketRepository
from app.repositories.math_repo import MathRepository
from app.repositories.tracking_repo import TrackingRepository
from app.schemas.aodp import RawGoldPricePayload, RawMarketHistoryPayload, RawMarketOrderPayload
from app.services.ingest_service import IngestService
from app.workers._health import DEFAULT_HEARTBEAT_PATH, touch_heartbeat

logger = logging.getLogger("nats_ingestor")


class NatsIngestorWorker:
    """Buffers AODP NATS orders & histories into bounded batches and persists to PostgreSQL."""

    def __init__(
        self,
        *,
        session_factory: async_sessionmaker[AsyncSession],
        event_bus: EventBus,
        aodp_client: AodpNatsClient,
        batch_size: int = 100,
        history_batch_size: int = 25,
        max_buffer_size: int = 5000,
        max_history_buffer_size: int = 500,
        retry_backoff_base_seconds: float = 2.0,
        retry_backoff_max_seconds: float = 15.0,
        publish_history_events: bool = False,
        flush_interval_seconds: float = 2.0,
        cleanup_interval_seconds: float = 1800.0,
        daily_cleanup_initial_delay_seconds: float = 60.0,
        daily_cleanup_interval_seconds: float = 21600.0,
        order_ttl_hours: int = 48,
        history_ttl_days_intraday: int = 14,
        history_ttl_days_daily: int = 60,
        gold_ttl_days: int = 90,
        done_order_ttl_days: int = 30,
        aodp_snapshot_ttl_days: int = 7,
        refresh_token_retention_days: int = 7,
        heartbeat_path: Path = DEFAULT_HEARTBEAT_PATH,
    ) -> None:
        self._session_factory = session_factory
        self._event_bus = event_bus
        self._aodp_client = aodp_client
        self._batch_size = batch_size
        self._history_batch_size = history_batch_size
        self._max_buffer_size = max_buffer_size
        self._max_history_buffer_size = max_history_buffer_size
        self._retry_backoff_base = retry_backoff_base_seconds
        self._retry_backoff_max = retry_backoff_max_seconds
        self._publish_history_events = publish_history_events
        self._flush_interval = flush_interval_seconds
        self._cleanup_interval = cleanup_interval_seconds
        self._daily_cleanup_initial_delay = daily_cleanup_initial_delay_seconds
        self._daily_cleanup_interval = daily_cleanup_interval_seconds
        self._order_ttl_hours = order_ttl_hours
        self._history_ttl_days_intraday = history_ttl_days_intraday
        self._history_ttl_days_daily = history_ttl_days_daily
        self._gold_ttl_days = gold_ttl_days
        self._done_order_ttl_days = done_order_ttl_days
        self._aodp_snapshot_ttl_days = aodp_snapshot_ttl_days
        self._refresh_token_retention_days = refresh_token_retention_days
        self._heartbeat_path = heartbeat_path
        self._order_buffer: list[RawMarketOrderPayload] = []
        self._history_buffer: list[RawMarketHistoryPayload] = []
        self._buffer_lock = asyncio.Lock()
        self._history_lock = asyncio.Lock()
        self._order_retry_after: float = 0.0
        self._order_retry_failures: int = 0
        self._history_retry_after: float = 0.0
        self._history_retry_failures: int = 0

    def _compute_backoff_delay(self, failures: int) -> float:
        exponent = min(max(failures - 1, 0), 10)
        return float(min(self._retry_backoff_max, self._retry_backoff_base * (2**exponent)))

    async def handle_order(self, payload: RawMarketOrderPayload) -> None:
        """Buffer an incoming order and flush immediately once ``batch_size`` is reached (unless in backoff)."""
        to_flush: list[RawMarketOrderPayload] = []
        now_mono = time.monotonic()
        async with self._buffer_lock:
            self._order_buffer.append(payload)
            if len(self._order_buffer) > self._max_buffer_size:
                dropped = len(self._order_buffer) - self._max_buffer_size
                self._order_buffer = self._order_buffer[-self._max_buffer_size :]
                logger.warning(
                    "Order buffer cap (%d) reached during backoff; dropping %d oldest orders.",
                    self._max_buffer_size,
                    dropped,
                )
            if len(self._order_buffer) >= self._batch_size and now_mono >= self._order_retry_after:
                to_flush = self._order_buffer
                self._order_buffer = []
        if to_flush:
            await self._persist_order_batch(to_flush)

    async def flush_pending_orders(self, *, respect_backoff: bool = False) -> int:
        """Flush all currently buffered orders to PostgreSQL and local NATS."""
        now_mono = time.monotonic()
        async with self._buffer_lock:
            if not self._order_buffer:
                return 0
            if respect_backoff and now_mono < self._order_retry_after:
                return 0
            batch = self._order_buffer
            self._order_buffer = []
        return await self._persist_order_batch(batch)

    async def _persist_order_batch(self, batch: list[RawMarketOrderPayload]) -> int:
        try:
            async with self._session_factory() as session:
                service = IngestService(MarketRepository(session), CatalogRepository(session), self._event_bus)
                stats, persisted = await service.ingest_orders(batch, source="aodp_nats")
                await session.commit()
        except Exception:
            async with self._buffer_lock:
                self._order_retry_failures += 1
                delay = self._compute_backoff_delay(self._order_retry_failures)
                self._order_retry_after = time.monotonic() + delay
                combined = batch + self._order_buffer
                if len(combined) > self._max_buffer_size:
                    dropped = len(combined) - self._max_buffer_size
                    logger.warning(
                        "Order buffer cap (%d) reached; dropping %d oldest orders.", self._max_buffer_size, dropped
                    )
                    combined = combined[-self._max_buffer_size :]
                self._order_buffer = combined
            logger.warning(
                "Order batch persist failed (attempt=%d); backing off %.1fs (buffered=%d).",
                self._order_retry_failures,
                delay,
                len(combined),
            )
            raise

        async with self._buffer_lock:
            self._order_retry_failures = 0
            self._order_retry_after = 0.0

        await service.publish_orders(persisted)
        logger.debug(
            "Flushed AODP order batch: received=%d accepted=%d skipped=%d",
            stats.received,
            stats.accepted,
            stats.skipped,
        )
        return stats.accepted

    async def handle_history(self, payload: RawMarketHistoryPayload) -> None:
        """Buffer an incoming history payload and flush in bounded batches (unless in backoff)."""
        to_flush: list[RawMarketHistoryPayload] = []
        now_mono = time.monotonic()
        async with self._history_lock:
            self._history_buffer.append(payload)
            if len(self._history_buffer) > self._max_history_buffer_size:
                dropped = len(self._history_buffer) - self._max_history_buffer_size
                self._history_buffer = self._history_buffer[-self._max_history_buffer_size :]
                logger.warning(
                    "History buffer cap (%d) reached during backoff; dropping %d oldest histories.",
                    self._max_history_buffer_size,
                    dropped,
                )
            if len(self._history_buffer) >= self._history_batch_size and now_mono >= self._history_retry_after:
                to_flush = self._history_buffer
                self._history_buffer = []
        if to_flush:
            await self._persist_history_batch(to_flush)

    async def flush_pending_histories(self, *, respect_backoff: bool = False) -> int:
        """Flush all currently buffered market histories to PostgreSQL."""
        now_mono = time.monotonic()
        async with self._history_lock:
            if not self._history_buffer:
                return 0
            if respect_backoff and now_mono < self._history_retry_after:
                return 0
            batch = self._history_buffer
            self._history_buffer = []
        return await self._persist_history_batch(batch)

    async def _persist_history_batch(self, batch: list[RawMarketHistoryPayload]) -> int:
        try:
            async with self._session_factory() as session:
                service = IngestService(MarketRepository(session), CatalogRepository(session), self._event_bus)
                stats, persisted = await service.ingest_histories(
                    batch,
                    source="aodp_nats",
                    intraday_ttl_days=self._history_ttl_days_intraday,
                    daily_ttl_days=self._history_ttl_days_daily,
                )
                await session.commit()
        except Exception:
            async with self._history_lock:
                self._history_retry_failures += 1
                delay = self._compute_backoff_delay(self._history_retry_failures)
                self._history_retry_after = time.monotonic() + delay
                combined = batch + self._history_buffer
                if len(combined) > self._max_history_buffer_size:
                    dropped = len(combined) - self._max_history_buffer_size
                    logger.warning(
                        "History buffer cap (%d) reached; dropping %d oldest histories.",
                        self._max_history_buffer_size,
                        dropped,
                    )
                    combined = combined[-self._max_history_buffer_size :]
                self._history_buffer = combined
            logger.warning(
                "History batch persist failed (attempt=%d); backing off %.1fs (buffered=%d).",
                self._history_retry_failures,
                delay,
                len(combined),
            )
            raise

        async with self._history_lock:
            self._history_retry_failures = 0
            self._history_retry_after = 0.0

        if self._publish_history_events:
            await service.publish_histories(persisted)
        return stats.accepted

    async def handle_gold(self, payload: RawGoldPricePayload) -> None:
        """Persist a gold price update."""
        async with self._session_factory() as session:
            service = IngestService(MarketRepository(session), CatalogRepository(session), self._event_bus)
            await service.ingest_gold_prices(payload)
            await session.commit()

    async def run_cleanup(self, *, batch_size: int = 5000) -> int:
        """Delete stale/expired market orders, committing after each bounded batch."""
        total_deleted = 0
        ts = datetime.now(UTC)
        while True:
            async with self._session_factory() as session:
                service = IngestService(MarketRepository(session), CatalogRepository(session), self._event_bus)
                deleted = await service.cleanup_stale_orders(
                    ttl_hours=self._order_ttl_hours,
                    now=ts,
                    batch_size=batch_size,
                    single_batch=True,
                )
                await session.commit()
            total_deleted += deleted
            if deleted < batch_size:
                break
        if total_deleted:
            logger.info("TTL cleanup removed %d stale/expired market orders.", total_deleted)
        return total_deleted

    async def run_daily_cleanup(self, *, now: datetime | None = None, batch_size: int = 5000) -> tuple[int, int, int]:
        """Delete old histories (per-batch commits), gold prices, and old ``done`` tracked orders."""
        ts = now or datetime.now(UTC)
        hist_deleted = 0
        while True:
            async with self._session_factory() as session:
                service = IngestService(MarketRepository(session), CatalogRepository(session), self._event_bus)
                batch_deleted = await service.cleanup_stale_histories(
                    intraday_ttl_days=self._history_ttl_days_intraday,
                    daily_ttl_days=self._history_ttl_days_daily,
                    now=ts,
                    batch_size=batch_size,
                    single_batch=True,
                )
                await session.commit()
            hist_deleted += batch_deleted
            if batch_deleted < batch_size:
                break

        async with self._session_factory() as session:
            service = IngestService(MarketRepository(session), CatalogRepository(session), self._event_bus)
            gold_deleted = await service.cleanup_stale_gold_prices(gold_ttl_days=self._gold_ttl_days, now=ts)
            done_deleted = await TrackingRepository(session).cleanup_old_done_orders(
                ttl_days=self._done_order_ttl_days,
                now=ts,
            )
            aodp_deleted = await MathRepository(session).cleanup_stale_aodp_snapshots(
                ttl_days=self._aodp_snapshot_ttl_days,
                now=ts,
            )
            tokens_deleted = await AuthRepository(session).cleanup_expired_refresh_tokens(
                retention_days=self._refresh_token_retention_days,
                now=ts,
            )
            await session.commit()
        if hist_deleted or gold_deleted or done_deleted or aodp_deleted or tokens_deleted:
            logger.info(
                "Daily retention cleanup removed histories=%d gold=%d done_orders=%d aodp_snapshots=%d refresh_tokens=%d.",
                hist_deleted,
                gold_deleted,
                done_deleted,
                aodp_deleted,
                tokens_deleted,
            )
        return hist_deleted, gold_deleted, done_deleted

    async def _periodic_flush_loop(self, stop_event: asyncio.Event) -> None:
        while not stop_event.is_set():
            with suppress(TimeoutError):
                await asyncio.wait_for(stop_event.wait(), timeout=self._flush_interval)
            if stop_event.is_set():
                break
            try:
                await self.flush_pending_orders(respect_backoff=True)
            except Exception:
                logger.exception("Error during periodic order batch flush.")
            try:
                await self.flush_pending_histories(respect_backoff=True)
            except Exception:
                logger.exception("Error during periodic history batch flush.")
            if self._event_bus.is_connected and self._aodp_client.is_connected:
                touch_heartbeat(self._heartbeat_path)

    async def _periodic_cleanup_loop(self, stop_event: asyncio.Event) -> None:
        while not stop_event.is_set():
            with suppress(TimeoutError):
                await asyncio.wait_for(stop_event.wait(), timeout=self._cleanup_interval)
            if stop_event.is_set():
                break
            try:
                await self.run_cleanup()
            except Exception:
                logger.exception("Error during periodic TTL cleanup.")

    async def _periodic_daily_cleanup_loop(self, stop_event: asyncio.Event) -> None:
        # Run first daily cleanup shortly after startup so frequent restarts never starve retention.
        with suppress(TimeoutError):
            await asyncio.wait_for(stop_event.wait(), timeout=self._daily_cleanup_initial_delay)
        while not stop_event.is_set():
            try:
                await self.run_daily_cleanup()
            except Exception:
                logger.exception("Error during daily retention cleanup.")
            with suppress(TimeoutError):
                await asyncio.wait_for(stop_event.wait(), timeout=self._daily_cleanup_interval)

    async def run(self, stop_event: asyncio.Event) -> None:
        """Run subscriptions and background flush/cleanup loops until ``stop_event`` is set."""
        flush_task: asyncio.Task[None] | None = None
        cleanup_task: asyncio.Task[None] | None = None
        daily_cleanup_task: asyncio.Task[None] | None = None
        try:
            await self._event_bus.connect()
            await self._aodp_client.connect_and_subscribe(
                on_order=self.handle_order,
                on_history=self.handle_history,
                on_gold=self.handle_gold,
            )
            touch_heartbeat(self._heartbeat_path)
            flush_task = asyncio.create_task(self._periodic_flush_loop(stop_event))
            cleanup_task = asyncio.create_task(self._periodic_cleanup_loop(stop_event))
            daily_cleanup_task = asyncio.create_task(self._periodic_daily_cleanup_loop(stop_event))
            await stop_event.wait()
        finally:
            # Drain upstream AODP first so no in-flight callbacks buffer orders after final flush.
            await self._aodp_client.close()
            tasks = [t for t in (flush_task, cleanup_task, daily_cleanup_task) if t is not None]
            for task in tasks:
                task.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
            try:
                await self.flush_pending_orders()
            except Exception:
                logger.exception("Final order batch flush failed during shutdown.")
            try:
                await self.flush_pending_histories()
            except Exception:
                logger.exception("Final history batch flush failed during shutdown.")
            await self._event_bus.close()


async def _run_main() -> None:
    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        with suppress(NotImplementedError):
            loop.add_signal_handler(sig, stop_event.set)

    worker = NatsIngestorWorker(
        session_factory=get_session_factory(),
        event_bus=NatsEventBus(settings.LOCAL_NATS_URL),
        aodp_client=AodpNatsClient(settings.resolved_aodp_nats_url()),
        publish_history_events=settings.PUBLISH_HISTORY_EVENTS,
        order_ttl_hours=settings.ORDER_TTL_HOURS,
        history_ttl_days_intraday=settings.HISTORY_TTL_DAYS_INTRADAY,
        history_ttl_days_daily=settings.HISTORY_TTL_DAYS_DAILY,
        gold_ttl_days=settings.GOLD_TTL_DAYS,
        done_order_ttl_days=settings.DONE_ORDER_TTL_DAYS,
        aodp_snapshot_ttl_days=settings.AODP_SNAPSHOT_TTL_DAYS,
        refresh_token_retention_days=settings.REFRESH_TOKEN_RETENTION_DAYS,
        heartbeat_path=Path("/tmp/healthy"),  # noqa: S108
    )
    try:
        await worker.run(stop_event)
    finally:
        await dispose_engine()


def main() -> int:
    """Process entrypoint for ``python -m app.workers.nats_ingestor``."""
    logging.basicConfig(level=settings.LOG_LEVEL, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    asyncio.run(_run_main())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
