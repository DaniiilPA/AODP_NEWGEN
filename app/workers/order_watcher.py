"""Background worker monitoring ``albion.order.upserted`` for undercut alerts."""

from __future__ import annotations

import asyncio
import logging
import signal
from contextlib import suppress
from pathlib import Path

from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import settings
from app.db.session import dispose_engine, get_session_factory
from app.infra.nats_bus import EventBus, NatsEventBus
from app.repositories.market_repo import MarketRepository
from app.repositories.tracking_repo import TrackingRepository
from app.schemas.events import (
    SUBJECT_ORDER_UPSERTED,
    SUBJECT_TRACKED_CHANGED,
    OrderUpsertedEvent,
    OutbidAlertEvent,
    TrackedChangedEvent,
)
from app.services.order_watcher_service import OrderWatcherService
from app.workers._health import DEFAULT_HEARTBEAT_PATH, touch_heartbeat

logger = logging.getLogger("order_watcher")


class OrderWatcherWorker:
    """Subscribes to internal NATS events and emits ``albion.alert.outbid`` alerts."""

    def __init__(
        self,
        *,
        session_factory: async_sessionmaker[AsyncSession],
        event_bus: EventBus,
        cache_refresh_interval_seconds: float = 60.0,
        heartbeat_interval_seconds: float = 30.0,
        heartbeat_path: Path = DEFAULT_HEARTBEAT_PATH,
    ) -> None:
        self._session_factory = session_factory
        self._event_bus = event_bus
        self._cache_refresh_interval = cache_refresh_interval_seconds
        self._heartbeat_interval = heartbeat_interval_seconds
        self._heartbeat_path = heartbeat_path
        self._lock = asyncio.Lock()
        self._watcher = OrderWatcherService(event_bus)

    async def reload_cache(self, *, recheck: bool = False) -> int:
        """Reload tracked orders cache from PostgreSQL and optionally recheck active orders."""
        alerts: list[OutbidAlertEvent] = []
        async with self._lock:
            async with self._session_factory() as session:
                tracking_repo = TrackingRepository(session)
                count = await self._watcher.reload_cache(tracking_repo)
                if recheck:
                    alerts, pending_updates = await self._watcher.recheck_active_orders_against_market(
                        repo=tracking_repo,
                        market_repo=MarketRepository(session),
                    )
                    if alerts:
                        await session.commit()
                    for upd in pending_updates:
                        self._watcher.apply_cache_update(upd)
        if alerts:
            await self._watcher.publish_alerts(alerts)
        return count

    async def handle_order_event_bytes(self, raw: bytes) -> int:
        """Decode ``OrderUpsertedEvent``, evaluate undercuts, commit, update cache, and publish."""
        try:
            event = OrderUpsertedEvent.model_validate_json(raw)
        except ValidationError as exc:
            logger.warning("Skipping malformed OrderUpsertedEvent (%d error(s)).", exc.error_count())
            return 0

        async with self._lock:
            async with self._session_factory() as session:
                alerts, pending_update = await self._watcher.handle_order_upserted(
                    event,
                    repo=TrackingRepository(session),
                    market_repo=MarketRepository(session),
                )
                if alerts:
                    await session.commit()
                    # Mutate in-memory antispam cache strictly after commit succeeds.
                    self._watcher.apply_cache_update(pending_update)
                elif pending_update is not None:
                    # Evict stale rows rejected by DB guards (deleted/repriced/ignored).
                    self._watcher.apply_cache_update(pending_update)
        if alerts:
            await self._watcher.publish_alerts(alerts)
        return len(alerts)

    async def handle_tracked_changed_bytes(self, raw: bytes) -> int:
        """Validate ``TrackedChangedEvent``, reload cache, and recheck active orders against market."""
        try:
            TrackedChangedEvent.model_validate_json(raw)
        except ValidationError as exc:
            logger.warning("Malformed TrackedChangedEvent (%d error(s)); reloading anyway.", exc.error_count())
        return await self.reload_cache(recheck=True)

    async def _periodic_refresh_loop(self, stop_event: asyncio.Event) -> None:
        while not stop_event.is_set():
            with suppress(TimeoutError):
                await asyncio.wait_for(stop_event.wait(), timeout=self._cache_refresh_interval)
            if stop_event.is_set():
                break
            try:
                await self.reload_cache(recheck=True)
                if self._event_bus.is_connected:
                    touch_heartbeat(self._heartbeat_path)
            except Exception:
                logger.exception("Error during periodic order-watcher cache refresh.")

    async def _heartbeat_loop(self, stop_event: asyncio.Event) -> None:
        while not stop_event.is_set():
            with suppress(TimeoutError):
                await asyncio.wait_for(stop_event.wait(), timeout=self._heartbeat_interval)
            if stop_event.is_set():
                break
            if self._event_bus.is_connected:
                touch_heartbeat(self._heartbeat_path)

    async def run(self, stop_event: asyncio.Event) -> None:
        """Connect to local NATS, subscribe first (no missed events), warm cache, and wait."""

        async def _on_order(raw: bytes) -> None:
            await self.handle_order_event_bytes(raw)

        async def _on_changed(raw: bytes) -> None:
            await self.handle_tracked_changed_bytes(raw)

        refresh_task: asyncio.Task[None] | None = None
        heartbeat_task: asyncio.Task[None] | None = None
        try:
            await self._event_bus.connect()
            # Subscribe BEFORE warming cache so changes occurring during load are not missed.
            await self._event_bus.subscribe(SUBJECT_ORDER_UPSERTED, _on_order)
            await self._event_bus.subscribe(SUBJECT_TRACKED_CHANGED, _on_changed)
            await self.reload_cache(recheck=True)
            touch_heartbeat(self._heartbeat_path)
            refresh_task = asyncio.create_task(self._periodic_refresh_loop(stop_event))
            heartbeat_task = asyncio.create_task(self._heartbeat_loop(stop_event))
            await stop_event.wait()
        finally:
            tasks = [t for t in (refresh_task, heartbeat_task) if t is not None]
            for task in tasks:
                task.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
            await self._event_bus.close()


async def _run_main() -> None:
    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        with suppress(NotImplementedError):
            loop.add_signal_handler(sig, stop_event.set)

    worker_ref: list[OrderWatcherWorker] = []

    async def _on_reconnect() -> None:
        if worker_ref:
            await worker_ref[0].reload_cache(recheck=True)

    worker = OrderWatcherWorker(
        session_factory=get_session_factory(),
        event_bus=NatsEventBus(settings.LOCAL_NATS_URL, on_reconnect=_on_reconnect),
        heartbeat_path=Path("/tmp/healthy"),  # noqa: S108
    )
    worker_ref.append(worker)
    try:
        await worker.run(stop_event)
    finally:
        await dispose_engine()


def main() -> int:
    """Process entrypoint for ``python -m app.workers.order_watcher``."""
    logging.basicConfig(level=settings.LOG_LEVEL, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    asyncio.run(_run_main())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
