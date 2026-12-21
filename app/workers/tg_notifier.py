"""Telegram notifier worker consuming ``albion.alert.outbid`` and ``albion.tracked.resolved``."""

from __future__ import annotations

import asyncio
import logging
import signal
from contextlib import suppress
from datetime import UTC, datetime

from aiogram import Bot, Dispatcher
from aiogram.fsm.storage.memory import MemoryStorage
from pydantic import ValidationError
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
from app.workers.tg.handlers.alerts import build_alerts_router
from app.workers.tg.handlers.market import build_market_router
from app.workers.tg.handlers.orders import build_orders_router
from app.workers.tg.keyboards import build_outbid_keyboard
from app.workers.tg.middlewares import AllowedChatsMiddleware
from app.workers.tg.sender import ThrottledTelegramSender

logger = logging.getLogger("tg_notifier")


class TgNotifierService:
    """Delivers synchronized outbid alert cards to all allowed personal Telegram chats."""

    def __init__(
        self,
        *,
        session_factory: async_sessionmaker[AsyncSession],
        sender: ThrottledTelegramSender,
        allowed_chat_ids: list[int],
    ) -> None:
        self._session_factory = session_factory
        self._sender = sender
        self._allowed_chat_ids = list(allowed_chat_ids)
        self._order_locks: dict[object, asyncio.Lock] = {}

    def _get_lock(self, tracked_order_id: object) -> asyncio.Lock:
        lock = self._order_locks.get(tracked_order_id)
        if lock is None:
            lock = asyncio.Lock()
            self._order_locks[tracked_order_id] = lock
        return lock

    async def handle_outbid_event_bytes(self, raw: bytes) -> int:
        """Render and send/edit an outbid card across all non-paused allowed chats."""
        try:
            event = OutbidAlertEvent.model_validate_json(raw)
        except ValidationError as exc:
            logger.warning("Skipping malformed OutbidAlertEvent (%d error(s)).", exc.error_count())
            return 0

        async with self._get_lock(event.tracked_order_id):
            async with self._session_factory() as session:
                catalog = CatalogRepository(session)
                tracking = TrackingRepository(session)
                order_row = await tracking.get_by_id(event.tracked_order_id)
                if order_row is None or order_row.status not in ("active", "outbid"):
                    return 0
                item = await catalog.get_item_by_unique_name(event.item_id)
                loc = await catalog.get_location_by_id(event.location_id)
                existing_alerts = await tracking.get_alerts_for_order(event.tracked_order_id)
                paused_chats = await tracking.list_paused_chat_ids()

            item_label = resolve_item_label(
                event.item_id,
                item.name_ru if item else None,
                item.name_en if item else None,
            )
            city_name = resolve_city_name(event.location_id, loc.name if loc else None)
            suggested_reprice = (
                event.competitor_price + 1 if event.auction_type == "request" else max(event.competitor_price - 1, 1)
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
                    )
                    for c in event.competitors
                ],
                source=event.source,
            )
            keyboard = build_outbid_keyboard(
                tracked_id=event.tracked_order_id,
                auction_type=event.auction_type,
                suggested_reprice=suggested_reprice,
            )

            msg_by_chat = {a.chat_id: a.message_id for a in existing_alerts}
            delivered = 0
            now = datetime.now(UTC)

            for chat_id in self._allowed_chat_ids:
                if chat_id in paused_chats:
                    continue
                existing_msg_id = msg_by_chat.get(chat_id)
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
                        sent_msg_id = await self._sender.send_html(
                            chat_id=chat_id,
                            text=text,
                            reply_markup=keyboard,
                        )
                except Exception:
                    logger.exception("Failed delivering outbid alert to chat_id=%s.", chat_id)
                    continue

                async with self._session_factory() as session:
                    await TrackingRepository(session).upsert_alert(
                        tracked_id=event.tracked_order_id,
                        chat_id=chat_id,
                        message_id=sent_msg_id,
                        now=now,
                    )
                    await session.commit()
                delivered += 1

            return delivered

    async def handle_resolved_event_bytes(self, raw: bytes) -> int:
        """Delete (or fallback-edit) active alert cards across all chats and clear DB links."""
        try:
            event = TrackedResolvedEvent.model_validate_json(raw)
        except ValidationError as exc:
            logger.warning("Skipping malformed TrackedResolvedEvent (%d error(s)).", exc.error_count())
            return 0

        async with self._get_lock(event.tracked_order_id):
            async with self._session_factory() as session:
                alerts = await TrackingRepository(session).get_alerts_for_order(event.tracked_order_id)

            if not alerts:
                self._order_locks.pop(event.tracked_order_id, None)
                return 0

            fallback = format_resolved_fallback(reason=event.reason, new_price=event.new_price)
            closed = 0
            for alert in alerts:
                try:
                    await self._sender.delete_or_close(
                        chat_id=alert.chat_id,
                        message_id=alert.message_id,
                        fallback_text=fallback,
                    )
                    closed += 1
                except Exception:
                    logger.exception(
                        "Failed closing alert card chat_id=%s message_id=%s.",
                        alert.chat_id,
                        alert.message_id,
                    )

            async with self._session_factory() as session:
                await TrackingRepository(session).delete_alerts_for_order(event.tracked_order_id)
                await session.commit()
            self._order_locks.pop(event.tracked_order_id, None)
            return closed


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
    dp.include_router(build_market_router(session_factory=session_factory))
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
    )
    dp = build_dispatcher(
        session_factory=session_factory,
        event_bus=event_bus,
        allowed_chat_ids=allowed_chat_ids,
    )

    await event_bus.connect()
    await event_bus.subscribe(SUBJECT_ALERT_OUTBID, notifier.handle_outbid_event_bytes)
    await event_bus.subscribe(SUBJECT_TRACKED_RESOLVED, notifier.handle_resolved_event_bytes)

    polling_task = asyncio.create_task(dp.start_polling(bot, handle_signals=False))
    stop_task = asyncio.create_task(stop_event.wait())
    try:
        done, pending = await asyncio.wait({polling_task, stop_task}, return_when=asyncio.FIRST_COMPLETED)
        for task in pending:
            task.cancel()
        if stop_task in done:
            await dp.stop_polling()
        await asyncio.gather(*pending, return_exceptions=True)
    finally:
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
