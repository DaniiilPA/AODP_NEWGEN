"""Telegram notifier worker consuming ``albion.alert.outbid`` and ``albion.tracked.resolved``."""

from __future__ import annotations

import asyncio
import logging
import signal
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from aiogram import Bot, Dispatcher
from aiogram.fsm.storage.memory import MemoryStorage
from pydantic import ValidationError
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import settings
from app.core.tg_formatting import (
    FormattedCompetitor,
    format_outbid_card,
    format_resolved_fallback,
    resolve_city_name,
    resolve_item_label,
)
from app.db.session import dispose_engine, get_session_factory
from app.infra.nats_bus import EventBus, NatsEventBus
from app.repositories.catalog_repo import CatalogRepository
from app.repositories.tracking_repo import TrackingRepository
from app.schemas.events import (
    SUBJECT_ALERT_OUTBID,
    SUBJECT_TRACKED_RESOLVED,
    OutbidAlertEvent,
    TrackedResolvedEvent,
)
from app.workers._health import touch_heartbeat
from app.workers.tg.handlers.alerts import build_alerts_router
from app.workers.tg.handlers.market import build_market_router
from app.workers.tg.handlers.orders import build_orders_router
from app.workers.tg.keyboards import build_outbid_keyboard
from app.workers.tg.middlewares import AllowedChatsMiddleware
from app.workers.tg.sender import ThrottledTelegramSender

logger = logging.getLogger("tg_notifier")
_MAX_PG_INT64 = 9_223_372_036_854_775_807


@dataclass(slots=True)
class _LockEntry:
    lock: asyncio.Lock
    refs: int = 0


class TgNotifierService:
    """Delivers synchronized outbid alert cards to all allowed personal Telegram chats."""

    def __init__(
        self,
        *,
        session_factory: async_sessionmaker[AsyncSession],
        sender: ThrottledTelegramSender,
        allowed_chat_ids: list[int],
        debounce_seconds: float = 0.0,
    ) -> None:
        self._session_factory = session_factory
        self._sender = sender
        self._allowed_chat_ids = list(allowed_chat_ids)
        self._debounce_seconds = debounce_seconds
        self._order_locks: dict[uuid.UUID, _LockEntry] = {}
        self._pending_events: dict[uuid.UUID, bytes] = {}
        self._debounce_tasks: dict[uuid.UUID, asyncio.Task[None]] = {}
        self._inflight_tasks: set[asyncio.Task[None]] = set()

    @asynccontextmanager
    async def _acquire_order_lock(self, tracked_order_id: uuid.UUID) -> AsyncIterator[None]:
        """Reference-counted per-order lock preventing pop-while-held races and leaks."""
        entry = self._order_locks.get(tracked_order_id)
        if entry is None:
            entry = _LockEntry(lock=asyncio.Lock())
            self._order_locks[tracked_order_id] = entry
        entry.refs += 1
        try:
            async with entry.lock:
                yield
        finally:
            entry.refs -= 1
            if entry.refs == 0 and self._order_locks.get(tracked_order_id) is entry:
                self._order_locks.pop(tracked_order_id, None)

    async def enqueue_outbid_event_bytes(self, raw: bytes) -> None:
        """Coalesce rapid ``OutbidAlertEvent`` bursts per order to avoid Telegram 429 edit storms."""
        if self._debounce_seconds <= 0.0:
            await self.handle_outbid_event_bytes(raw)
            return
        try:
            event = OutbidAlertEvent.model_validate_json(raw)
        except ValidationError as exc:
            logger.warning("Skipping malformed OutbidAlertEvent (%d error(s)).", exc.error_count())
            return

        oid = event.tracked_order_id
        self._pending_events[oid] = raw
        if oid not in self._debounce_tasks or self._debounce_tasks[oid].done():
            self._debounce_tasks[oid] = asyncio.create_task(self._flush_debounced_order(oid))

    async def _flush_debounced_order(self, oid: uuid.UUID) -> None:
        current = asyncio.current_task()
        try:
            await asyncio.sleep(self._debounce_seconds)
            # Detach BEFORE entering handle_outbid_event_bytes so resolved/shutdown
            # never cancels an in-flight Telegram send between send_html and upsert_alert.
            if self._debounce_tasks.get(oid) is current:
                self._debounce_tasks.pop(oid, None)
            raw = self._pending_events.pop(oid, None)
            if raw is not None:
                if current is not None:
                    self._inflight_tasks.add(current)
                await self.handle_outbid_event_bytes(raw)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Error flushing debounced outbid event for order=%s.", oid)
        finally:
            if current is not None:
                self._inflight_tasks.discard(current)
            if self._debounce_tasks.get(oid) is current:
                self._debounce_tasks.pop(oid, None)

    async def drain_pending(self) -> None:
        """Cancel sleeping debounce timers, wait for in-flight sends, and flush queued events."""
        sleepers = list(self._debounce_tasks.values())
        self._debounce_tasks.clear()
        for task in sleepers:
            task.cancel()
        if sleepers:
            await asyncio.gather(*sleepers, return_exceptions=True)

        inflight = list(self._inflight_tasks)
        if inflight:
            with suppress(TimeoutError):
                await asyncio.wait_for(asyncio.gather(*inflight, return_exceptions=True), timeout=5.0)

        pending = list(self._pending_events.values())
        self._pending_events.clear()
        for raw in pending:
            with suppress(Exception):
                await self.handle_outbid_event_bytes(raw)

    async def handle_outbid_event_bytes(self, raw: bytes) -> int:
        """Render and send/edit an outbid card across all allowed chats."""
        try:
            event = OutbidAlertEvent.model_validate_json(raw)
        except ValidationError as exc:
            logger.warning("Skipping malformed OutbidAlertEvent (%d error(s)).", exc.error_count())
            return 0

        async with self._acquire_order_lock(event.tracked_order_id):
            async with self._session_factory() as session:
                catalog = CatalogRepository(session)
                tracking = TrackingRepository(session)
                order_row = await tracking.get_by_id(event.tracked_order_id)
                if order_row is None or order_row.status != "outbid" or order_row.my_price != event.my_price:
                    return 0
                item = await catalog.get_item_by_unique_name(event.item_id)
                loc = await catalog.get_location_by_id(event.location_id)
                existing_alerts = await tracking.get_alerts_for_order(event.tracked_order_id)
                paused_chats = await tracking.list_paused_chat_ids()

            now = datetime.now(UTC)
            item_label = resolve_item_label(
                event.item_id,
                item.name_ru if item else None,
                item.name_en if item else None,
            )
            city_name = resolve_city_name(event.location_id, loc.name if loc else None)
            suggested_reprice = (
                min(event.competitor_price + 1, _MAX_PG_INT64)
                if event.auction_type == "request"
                else max(event.competitor_price - 1, 1)
            )
            text = format_outbid_card(
                item_id=event.item_id,
                item_label=item_label,
                location_name=city_name,
                auction_type=event.auction_type,
                quality=event.quality,
                character_name=event.character_name,
                my_price=event.my_price,
                outbid_count=event.outbid_count,
                total_competitors_count=event.total_competitors_count,
                total_competitors_amount=event.total_competitors_amount,
                competitors=[
                    FormattedCompetitor(
                        unit_price=c.unit_price,
                        amount=c.amount,
                        diff=c.diff,
                        quality=c.quality,
                        updated_at=c.updated_at,
                    )
                    for c in event.competitors
                ],
                source=event.source,
                now=now,
            )
            keyboard = build_outbid_keyboard(
                tracked_id=event.tracked_order_id,
                auction_type=event.auction_type,
                suggested_reprice=suggested_reprice,
            )

            msg_by_chat = {a.chat_id: a.message_id for a in existing_alerts}
            delivered = 0

            for chat_id in self._allowed_chat_ids:
                existing_msg_id = msg_by_chat.get(chat_id)
                is_paused = chat_id in paused_chats
                if is_paused and existing_msg_id is None:
                    continue

                sent_msg_id: int | None = None
                try:
                    if existing_msg_id is not None:
                        sent_msg_id = await self._sender.edit_html(
                            chat_id=chat_id,
                            message_id=existing_msg_id,
                            text=text,
                            reply_markup=keyboard,
                        )
                    if sent_msg_id is None:
                        if is_paused:
                            # Never push a new card to a paused chat.
                            continue
                        sent_msg_id = await self._sender.send_html(
                            chat_id=chat_id,
                            text=text,
                            reply_markup=keyboard,
                        )
                except Exception:
                    logger.exception("Failed delivering outbid alert to chat_id=%s.", chat_id)
                    continue

                try:
                    async with self._session_factory() as session:
                        await TrackingRepository(session).upsert_alert(
                            tracked_id=event.tracked_order_id,
                            chat_id=chat_id,
                            message_id=sent_msg_id,
                            now=now,
                        )
                        await session.commit()
                except IntegrityError:
                    logger.info(
                        "Tracked order %s was deleted while delivering alert to chat_id=%s; closing message.",
                        event.tracked_order_id,
                        chat_id,
                    )
                    with suppress(Exception):
                        await self._sender.delete_or_close(
                            chat_id=chat_id,
                            message_id=sent_msg_id,
                            fallback_text=format_resolved_fallback(reason="deleted"),
                        )
                    return delivered
                delivered += 1

            return delivered

    async def handle_resolved_event_bytes(self, raw: bytes) -> int:
        """Delete (or fallback-edit) active alert cards across chats and remove closed DB links."""
        try:
            event = TrackedResolvedEvent.model_validate_json(raw)
        except ValidationError as exc:
            logger.warning("Skipping malformed TrackedResolvedEvent (%d error(s)).", exc.error_count())
            return 0

        # Cancel any queued debounced outbid event for this resolved order.
        self._pending_events.pop(event.tracked_order_id, None)
        pending_task = self._debounce_tasks.pop(event.tracked_order_id, None)
        if pending_task is not None:
            pending_task.cancel()

        async with self._acquire_order_lock(event.tracked_order_id):
            async with self._session_factory() as session:
                alerts = await TrackingRepository(session).get_alerts_for_order(event.tracked_order_id)

            if not alerts:
                return 0

            fallback = format_resolved_fallback(reason=event.reason, new_price=event.new_price)
            closed_chat_ids: list[int] = []
            for alert in alerts:
                try:
                    await self._sender.delete_or_close(
                        chat_id=alert.chat_id,
                        message_id=alert.message_id,
                        fallback_text=fallback,
                    )
                    closed_chat_ids.append(alert.chat_id)
                except Exception:
                    logger.exception(
                        "Failed closing alert card chat_id=%s message_id=%s.",
                        alert.chat_id,
                        alert.message_id,
                    )

            if closed_chat_ids:
                async with self._session_factory() as session:
                    tracking = TrackingRepository(session)
                    for chat_id in closed_chat_ids:
                        await tracking.delete_alert_for_chat(tracked_id=event.tracked_order_id, chat_id=chat_id)
                    await session.commit()
            return len(closed_chat_ids)


def build_dispatcher(
    *,
    session_factory: async_sessionmaker[AsyncSession],
    event_bus: EventBus,
    allowed_chat_ids: list[int],
) -> Dispatcher:
    """Wire ``AllowedChatsMiddleware`` and all command/callback routers."""
    dp = Dispatcher(storage=MemoryStorage())
    middleware = AllowedChatsMiddleware(frozenset(allowed_chat_ids))
    dp.message.middleware(middleware)
    dp.callback_query.middleware(middleware)
    dp.include_router(build_alerts_router(session_factory=session_factory, event_bus=event_bus))
    dp.include_router(build_orders_router(session_factory=session_factory, event_bus=event_bus))
    dp.include_router(build_market_router(session_factory=session_factory, event_bus=event_bus))
    return dp


async def _run_main() -> None:
    token = settings.TELEGRAM_BOT_TOKEN.strip()
    allowed_chat_ids = settings.resolved_telegram_chat_ids()
    if not token:
        raise RuntimeError("TELEGRAM_BOT_TOKEN is required to run tg_notifier.")
    if not allowed_chat_ids:
        raise RuntimeError("At least one chat ID must be set in TELEGRAM_ALLOWED_CHAT_IDS.")

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        with suppress(NotImplementedError):
            loop.add_signal_handler(sig, stop_event.set)

    session_factory = get_session_factory()
    event_bus = NatsEventBus(settings.LOCAL_NATS_URL)
    bot = Bot(token=token)
    sender = ThrottledTelegramSender(bot)
    notifier = TgNotifierService(
        session_factory=session_factory,
        sender=sender,
        allowed_chat_ids=allowed_chat_ids,
        debounce_seconds=0.35,
    )
    dp = build_dispatcher(
        session_factory=session_factory,
        event_bus=event_bus,
        allowed_chat_ids=allowed_chat_ids,
    )

    async def _on_outbid(raw: bytes) -> None:
        await notifier.enqueue_outbid_event_bytes(raw)

    async def _on_resolved(raw: bytes) -> None:
        await notifier.handle_resolved_event_bytes(raw)

    heartbeat_path = Path("/tmp/healthy")

    async def _heartbeat_loop() -> None:
        while not stop_event.is_set():
            if event_bus.is_connected:
                touch_heartbeat(heartbeat_path)
            with suppress(TimeoutError):
                await asyncio.wait_for(stop_event.wait(), timeout=30.0)

    polling_task: asyncio.Task[None] | None = None
    stop_task: asyncio.Task[bool] | None = None
    hb_task: asyncio.Task[None] | None = None
    try:
        await event_bus.connect()
        await event_bus.subscribe(SUBJECT_ALERT_OUTBID, _on_outbid)
        await event_bus.subscribe(SUBJECT_TRACKED_RESOLVED, _on_resolved)

        touch_heartbeat(heartbeat_path)
        hb_task = asyncio.create_task(_heartbeat_loop())
        polling_task = asyncio.create_task(dp.start_polling(bot, handle_signals=False))
        stop_task = asyncio.create_task(stop_event.wait())
        done, _ = await asyncio.wait({polling_task, stop_task}, return_when=asyncio.FIRST_COMPLETED)

        if stop_task in done:
            with suppress(RuntimeError):
                await dp.stop_polling()
            try:
                await asyncio.wait_for(polling_task, timeout=5.0)
            except (TimeoutError, asyncio.CancelledError):
                polling_task.cancel()
                with suppress(asyncio.CancelledError):
                    await polling_task
        else:
            stop_task.cancel()
            with suppress(asyncio.CancelledError):
                await stop_task
            polling_task.result()
    finally:
        if hb_task is not None:
            hb_task.cancel()
            await asyncio.gather(hb_task, return_exceptions=True)
        await notifier.drain_pending()
        await event_bus.close()
        await bot.session.close()
        await dispose_engine()


def main() -> int:
    """Process entrypoint for ``python -m app.workers.tg_notifier``."""
    logging.basicConfig(level=settings.LOG_LEVEL, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    asyncio.run(_run_main())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
