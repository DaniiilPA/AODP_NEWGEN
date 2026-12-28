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
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import BotCommand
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
from app.repositories.market_repo import MarketRepository
from app.repositories.tracking_repo import TrackingRepository
from app.schemas.events import (
    SUBJECT_ALERT_OUTBID,
    SUBJECT_TRACKED_RESOLVED,
    MarketSource,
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
_UNREACHABLE_COOLDOWN_SECONDS = 900.0


def _is_chat_not_found_error(exc: Exception) -> bool:
    return isinstance(exc, TelegramBadRequest) and "chat not found" in str(exc).lower()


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
        self._pending_events: dict[uuid.UUID, tuple[int, int, datetime, bytes]] = {}
        self._debounce_tasks: dict[uuid.UUID, asyncio.Task[None]] = {}
        self._inflight_tasks: set[asyncio.Task[None]] = set()
        self._unreachable_until: dict[int, float] = {}

    def _is_chat_unreachable(self, chat_id: int) -> bool:
        until = self._unreachable_until.get(chat_id)
        if until is None:
            return False
        if asyncio.get_running_loop().time() >= until:
            self._unreachable_until.pop(chat_id, None)
            return False
        return True

    def _mark_chat_unreachable(self, chat_id: int, exc: Exception) -> None:
        self._unreachable_until[chat_id] = asyncio.get_running_loop().time() + _UNREACHABLE_COOLDOWN_SECONDS
        logger.warning(
            "Chat %s is unreachable (%s); suppressing outbound sends for %.0fs.",
            chat_id,
            exc,
            _UNREACHABLE_COOLDOWN_SECONDS,
        )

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
        prev = self._pending_events.get(oid)
        if prev is None:
            should_replace = True
        elif event.my_price == prev[0]:
            should_replace = (event.outbid_count, event.detected_at) >= (prev[1], prev[2])
        else:
            should_replace = event.detected_at >= prev[2]
        if should_replace:
            self._pending_events[oid] = (event.my_price, event.outbid_count, event.detected_at, raw)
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
            entry = self._pending_events.pop(oid, None)
            if entry is not None:
                _, _, _, raw = entry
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
        for _, _, _, raw in pending:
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
                if (
                    order_row is None
                    or order_row.status != "outbid"
                    or order_row.alert_dismissed
                    or order_row.my_price != event.my_price
                    or event.outbid_count < order_row.outbid_count
                ):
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
            sent_in_loop: list[tuple[int, int]] = []

            for chat_id in self._allowed_chat_ids:
                if self._is_chat_unreachable(chat_id):
                    continue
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
                except TelegramForbiddenError as exc:
                    self._mark_chat_unreachable(chat_id, exc)
                    continue
                except Exception as exc:
                    if _is_chat_not_found_error(exc):
                        self._mark_chat_unreachable(chat_id, exc)
                        continue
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
                        "Tracked order %s was deleted while delivering alert to chat_id=%s; closing sent messages.",
                        event.tracked_order_id,
                        chat_id,
                    )
                    fallback = format_resolved_fallback(reason="deleted")
                    for cleanup_chat_id, cleanup_msg_id in [*sent_in_loop, (chat_id, sent_msg_id)]:
                        with suppress(Exception):
                            await self._sender.delete_or_close(
                                chat_id=cleanup_chat_id,
                                message_id=cleanup_msg_id,
                                fallback_text=fallback,
                            )
                    return 0
                sent_in_loop.append((chat_id, sent_msg_id))
                delivered += 1

            return delivered

    async def handle_resolved_event_bytes(self, raw: bytes) -> int:
        """Delete (or fallback-edit) active alert cards across chats and remove closed DB links."""
        try:
            event = TrackedResolvedEvent.model_validate_json(raw)
        except ValidationError as exc:
            logger.warning("Skipping malformed TrackedResolvedEvent (%d error(s)).", exc.error_count())
            return 0

        if event.reason != "dismissed":
            # Cancel any queued debounced outbid event that is not newer than this resolution.
            pending = self._pending_events.get(event.tracked_order_id)
            if pending is None or pending[2] <= event.resolved_at:
                self._pending_events.pop(event.tracked_order_id, None)
                pending_task = self._debounce_tasks.pop(event.tracked_order_id, None)
                if pending_task is not None:
                    pending_task.cancel()

        async with self._acquire_order_lock(event.tracked_order_id):
            async with self._session_factory() as session:
                tracking = TrackingRepository(session)
                order_row = await tracking.get_by_id(event.tracked_order_id)
                if event.reason == "dismissed":
                    if order_row is not None and order_row.status == "outbid" and not order_row.alert_dismissed:
                        return 0
                    pending = self._pending_events.get(event.tracked_order_id)
                    if pending is None or pending[2] <= event.resolved_at:
                        self._pending_events.pop(event.tracked_order_id, None)
                        pending_task = self._debounce_tasks.pop(event.tracked_order_id, None)
                        if pending_task is not None:
                            pending_task.cancel()
                elif (
                    event.reason != "deleted"
                    and order_row is not None
                    and order_row.status == "outbid"
                    and order_row.last_notified_at is not None
                    and order_row.last_notified_at > event.resolved_at
                ):
                    return 0
                alerts = await tracking.get_alerts_for_order(event.tracked_order_id)

            db_chat_ids = {a.chat_id for a in alerts}
            targets: dict[int, int] = {a.chat_id: a.message_id for a in alerts}
            for cid, mid in event.alert_targets:
                targets.setdefault(cid, mid)

            if not targets:
                return 0

            fallback = format_resolved_fallback(reason=event.reason, new_price=event.new_price)
            closed_count = 0
            closed_db_chat_ids: list[int] = []
            for chat_id, message_id in targets.items():
                try:
                    await self._sender.delete_or_close(
                        chat_id=chat_id,
                        message_id=message_id,
                        fallback_text=fallback,
                    )
                    closed_count += 1
                    if chat_id in db_chat_ids:
                        closed_db_chat_ids.append(chat_id)
                except Exception:
                    logger.exception(
                        "Failed closing alert card chat_id=%s message_id=%s.",
                        chat_id,
                        message_id,
                    )

            if closed_db_chat_ids:
                async with self._session_factory() as session:
                    tracking = TrackingRepository(session)
                    for chat_id in closed_db_chat_ids:
                        await tracking.delete_alert_for_chat(tracked_id=event.tracked_order_id, chat_id=chat_id)
                    await session.commit()
            return closed_count

    async def reconcile_alerts(self) -> tuple[int, int]:
        """Reconcile DB alert cards against ``tracked_orders`` after restarts or delivery errors.

        Pass 1 closes lingering alert cards whose tracked order is no longer ``outbid``.
        Pass 2 sends missing alert cards for ``outbid`` orders to non-paused allowed chats.
        """
        closed_count = 0
        sent_count = 0
        now = datetime.now(UTC)

        # Pass 1: close stale alert cards for orders no longer in 'outbid' status.
        async with self._session_factory() as session:
            stale_rows = await TrackingRepository(session).list_stale_alerts()
        stale_by_order: dict[uuid.UUID, list[tuple[int, int, str]]] = {}
        for tid, chat_id, msg_id, status in stale_rows:
            stale_by_order.setdefault(tid, []).append((chat_id, msg_id, status))

        for tid in stale_by_order:
            async with self._acquire_order_lock(tid):
                async with self._session_factory() as session:
                    tracking = TrackingRepository(session)
                    order_row = await tracking.get_by_id(tid)
                    if order_row is not None and order_row.status == "outbid" and not order_row.alert_dismissed:
                        continue
                    alerts = await tracking.get_alerts_for_order(tid)
                    if not alerts:
                        continue
                    if order_row is not None and order_row.status == "outbid" and order_row.alert_dismissed:
                        reason = "dismissed"
                    else:
                        status_val = order_row.status if order_row is not None else "deleted"
                        if status_val == "ignored":
                            reason = "ignored"
                        elif status_val in ("done", "paused"):
                            reason = "closed"
                        elif status_val == "active":
                            reason = "repriced"
                        else:
                            reason = "deleted"
                fallback = format_resolved_fallback(reason=reason)
                closed_chat_ids: list[int] = []
                for alert in alerts:
                    try:
                        await self._sender.delete_or_close(
                            chat_id=alert.chat_id,
                            message_id=alert.message_id,
                            fallback_text=fallback,
                        )
                        closed_chat_ids.append(alert.chat_id)
                        closed_count += 1
                    except Exception:
                        logger.exception(
                            "Reconcile failed closing stale alert chat_id=%s message_id=%s.",
                            alert.chat_id,
                            alert.message_id,
                        )
                if closed_chat_ids:
                    async with self._session_factory() as session:
                        tracking = TrackingRepository(session)
                        for chat_id in closed_chat_ids:
                            await tracking.delete_alert_for_chat(tracked_id=tid, chat_id=chat_id)
                        await session.commit()

        # Pass 2: deliver missing cards for 'outbid' orders to non-paused allowed chats.
        async with self._session_factory() as session:
            tracking = TrackingRepository(session)
            outbid_orders = await tracking.list_outbid_orders_for_reconcile()
            paused_chats = await tracking.list_paused_chat_ids()
            alerts_by_order = await tracking.list_alerts_for_orders([o.id for o in outbid_orders])

        target_chats = [
            cid for cid in self._allowed_chat_ids if cid not in paused_chats and not self._is_chat_unreachable(cid)
        ]
        if not target_chats:
            return closed_count, sent_count

        for order in outbid_orders:
            existing_chat_ids = {a.chat_id for a in alerts_by_order.get(order.id, [])}
            if all(cid in existing_chat_ids for cid in target_chats):
                continue

            async with self._acquire_order_lock(order.id):
                async with self._session_factory() as session:
                    tracking = TrackingRepository(session)
                    order_row = await tracking.get_by_id(order.id)
                    if order_row is None or order_row.status != "outbid" or order_row.alert_dismissed:
                        continue
                    current_alerts = await tracking.get_alerts_for_order(order.id)
                    current_paused = await tracking.list_paused_chat_ids()
                    current_chat_ids = {a.chat_id for a in current_alerts}
                    still_missing = [
                        cid
                        for cid in self._allowed_chat_ids
                        if cid not in current_paused
                        and cid not in current_chat_ids
                        and not self._is_chat_unreachable(cid)
                    ]
                    if not still_missing:
                        continue

                    catalog = CatalogRepository(session)
                    item = await catalog.get_item_by_unique_name(order_row.item_id)
                    loc = await catalog.get_location_by_id(order_row.location_id)
                    own_ids = list(await tracking.list_all_own_order_ids(recent_done_hours=settings.ORDER_TTL_HOURS))
                    if order_row.my_order_id is not None and order_row.my_order_id not in own_ids:
                        own_ids.append(order_row.my_order_id)

                    top_rows, total_count, total_amount = await MarketRepository(session).get_competing_orders(
                        item_id=order_row.item_id,
                        location_id=order_row.location_id,
                        auction_type=order_row.auction_type,
                        tracked_quality=order_row.quality,
                        my_price=order_row.my_price,
                        exclude_order_ids=own_ids,
                        now=now,
                        limit=5,
                        freshness_minutes=settings.COMPETITOR_FRESHNESS_MINUTES,
                    )
                    stored_comps = (
                        (await tracking.list_competitors_for_tracked_ids([order_row.id])).get(order_row.id, [])
                        if (total_count == 0 or not top_rows)
                        else []
                    )

                    item_label = resolve_item_label(
                        order_row.item_id,
                        item.name_ru if item else None,
                        item.name_en if item else None,
                    )
                    city_name = resolve_city_name(order_row.location_id, loc.name if loc else None)
                    tracked_id = order_row.id
                    item_id = order_row.item_id
                    auction_type = order_row.auction_type
                    quality = order_row.quality
                    character_name = order_row.character_name
                    my_price = order_row.my_price
                    outbid_count = max(order_row.outbid_count, 1)
                    last_notified_price = order_row.last_notified_price
                    last_notified_at = order_row.last_notified_at

                competitors: list[FormattedCompetitor] = []
                best_comp_price: int | None = None
                source: MarketSource = "aodp_nats"
                if total_count > 0 and top_rows:
                    for comp in top_rows:
                        row_diff = (
                            (comp.unit_price - my_price) if auction_type == "request" else (my_price - comp.unit_price)
                        )
                        competitors.append(
                            FormattedCompetitor(
                                unit_price=comp.unit_price,
                                amount=comp.amount,
                                diff=max(row_diff, 1),
                                quality=comp.quality,
                                updated_at=comp.updated_at,
                            )
                        )
                    best_comp_price = int(top_rows[0].unit_price)
                    source = "my_client" if top_rows[0].source == "my_client" else "aodp_nats"
                elif stored_comps:
                    beating = [
                        c
                        for c in stored_comps
                        if c.competitor_order_id not in own_ids
                        and (
                            (auction_type == "request" and c.unit_price > my_price)
                            or (auction_type == "offer" and c.unit_price < my_price)
                        )
                    ]
                    if beating:
                        beating.sort(key=lambda c: c.unit_price, reverse=(auction_type == "request"))
                        for comp_row in beating[:5]:
                            row_diff = (
                                (comp_row.unit_price - my_price)
                                if auction_type == "request"
                                else (my_price - comp_row.unit_price)
                            )
                            competitors.append(
                                FormattedCompetitor(
                                    unit_price=comp_row.unit_price,
                                    amount=comp_row.amount,
                                    diff=max(row_diff, 1),
                                    quality=quality,
                                    updated_at=comp_row.last_seen_at,
                                )
                            )
                        best_comp_price = int(beating[0].unit_price)
                        total_count = len(beating)
                        total_amount = sum(int(c.amount) for c in beating)

                if best_comp_price is None:
                    if last_notified_price is not None and (
                        (auction_type == "request" and last_notified_price > my_price)
                        or (auction_type == "offer" and last_notified_price < my_price)
                    ):
                        diff = (
                            (last_notified_price - my_price)
                            if auction_type == "request"
                            else (my_price - last_notified_price)
                        )
                        competitors = [
                            FormattedCompetitor(
                                unit_price=last_notified_price,
                                amount=1,
                                diff=max(diff, 1),
                                quality=quality,
                                updated_at=last_notified_at,
                            )
                        ]
                        best_comp_price = last_notified_price
                        total_count = 1
                        total_amount = 1
                    else:
                        continue

                suggested_reprice = (
                    min(best_comp_price + 1, _MAX_PG_INT64)
                    if auction_type == "request"
                    else max(best_comp_price - 1, 1)
                )
                text = format_outbid_card(
                    item_id=item_id,
                    item_label=item_label,
                    location_name=city_name,
                    auction_type=auction_type,
                    quality=quality,
                    character_name=character_name,
                    my_price=my_price,
                    outbid_count=outbid_count,
                    total_competitors_count=total_count,
                    total_competitors_amount=total_amount,
                    competitors=competitors,
                    source=source,
                    now=now,
                )
                keyboard = build_outbid_keyboard(
                    tracked_id=tracked_id,
                    auction_type=auction_type,
                    suggested_reprice=suggested_reprice,
                )

                sent_in_loop: list[tuple[int, int]] = []
                order_sent = 0
                aborted = False
                for chat_id in still_missing:
                    try:
                        sent_msg_id = await self._sender.send_html(
                            chat_id=chat_id,
                            text=text,
                            reply_markup=keyboard,
                        )
                    except TelegramForbiddenError as exc:
                        self._mark_chat_unreachable(chat_id, exc)
                        continue
                    except Exception as exc:
                        if _is_chat_not_found_error(exc):
                            self._mark_chat_unreachable(chat_id, exc)
                            continue
                        logger.exception("Reconcile failed sending missing alert to chat_id=%s.", chat_id)
                        continue
                    try:
                        async with self._session_factory() as session:
                            await TrackingRepository(session).upsert_alert(
                                tracked_id=tracked_id,
                                chat_id=chat_id,
                                message_id=sent_msg_id,
                                now=now,
                            )
                            await session.commit()
                    except IntegrityError:
                        fallback = format_resolved_fallback(reason="deleted")
                        for cleanup_chat_id, cleanup_msg_id in [*sent_in_loop, (chat_id, sent_msg_id)]:
                            with suppress(Exception):
                                await self._sender.delete_or_close(
                                    chat_id=cleanup_chat_id,
                                    message_id=cleanup_msg_id,
                                    fallback_text=fallback,
                                )
                        aborted = True
                        break
                    sent_in_loop.append((chat_id, sent_msg_id))
                    order_sent += 1
                if not aborted:
                    sent_count += order_sent

        return closed_count, sent_count


def build_dispatcher(
    *,
    session_factory: async_sessionmaker[AsyncSession],
    event_bus: EventBus,
    allowed_chat_ids: list[int],
) -> Dispatcher:
    """Wire ``AllowedChatsMiddleware`` and all command/callback routers."""
    dp = Dispatcher(storage=MemoryStorage())
    middleware = AllowedChatsMiddleware(frozenset(allowed_chat_ids))
    dp.message.outer_middleware(middleware)
    dp.callback_query.outer_middleware(middleware)
    dp.include_router(build_alerts_router(session_factory=session_factory, event_bus=event_bus))
    dp.include_router(build_orders_router(session_factory=session_factory, event_bus=event_bus))
    dp.include_router(build_market_router(session_factory=session_factory, event_bus=event_bus))
    return dp


async def _run_main() -> None:
    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        with suppress(NotImplementedError):
            loop.add_signal_handler(sig, stop_event.set)

    token = settings.TELEGRAM_BOT_TOKEN.strip()
    allowed_chat_ids = settings.resolved_telegram_chat_ids()
    if not token:
        logger.warning(
            "TELEGRAM_BOT_TOKEN is empty; tg_notifier will stay idle until stopped (set token in .env and restart)."
        )
        await stop_event.wait()
        return
    if not allowed_chat_ids:
        logger.warning(
            "TELEGRAM_ALLOWED_CHAT_IDS is empty; tg_notifier will stay idle until stopped (configure chat IDs and restart)."
        )
        await stop_event.wait()
        return

    reconcile_trigger = asyncio.Event()

    async def _on_reconnect() -> None:
        reconcile_trigger.set()

    session_factory = get_session_factory()
    event_bus = NatsEventBus(settings.LOCAL_NATS_URL, on_reconnect=_on_reconnect)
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

    heartbeat_path = Path("/tmp/healthy")  # noqa: S108

    async def _heartbeat_loop() -> None:
        while not stop_event.is_set():
            if event_bus.is_connected:
                touch_heartbeat(heartbeat_path)
            with suppress(TimeoutError):
                await asyncio.wait_for(stop_event.wait(), timeout=30.0)

    async def _reconcile_loop() -> None:
        while not stop_event.is_set():
            trigger_wait = asyncio.create_task(reconcile_trigger.wait())
            stop_wait = asyncio.create_task(stop_event.wait())
            try:
                done, pending = await asyncio.wait(
                    {trigger_wait, stop_wait},
                    timeout=60.0,
                    return_when=asyncio.FIRST_COMPLETED,
                )
                for task in pending:
                    task.cancel()
                if pending:
                    await asyncio.gather(*pending, return_exceptions=True)
                if stop_event.is_set():
                    break
                if trigger_wait in done:
                    reconcile_trigger.clear()
            except asyncio.CancelledError:
                for task in (trigger_wait, stop_wait):
                    task.cancel()
                await asyncio.gather(trigger_wait, stop_wait, return_exceptions=True)
                raise
            try:
                await notifier.reconcile_alerts()
            except Exception:
                logger.exception("Error during periodic Telegram alert reconciliation.")

    polling_task: asyncio.Task[None] | None = None
    stop_task: asyncio.Task[bool] | None = None
    hb_task: asyncio.Task[None] | None = None
    reconcile_task: asyncio.Task[None] | None = None
    try:
        await event_bus.connect()
        await event_bus.subscribe(SUBJECT_ALERT_OUTBID, _on_outbid)
        await event_bus.subscribe(SUBJECT_TRACKED_RESOLVED, _on_resolved)

        try:
            await bot.set_my_commands(
                [
                    BotCommand(command="orders", description="Управление ордерами"),
                    BotCommand(command="ignored", description="Чёрный список предметов"),
                    BotCommand(command="book", description="Быстрый стакан по городам"),
                    BotCommand(command="watch", description="Вручную добавить ордер"),
                    BotCommand(command="food", description="Рыбные соусы и профит еды"),
                    BotCommand(command="ench", description="Калькулятор зачарования (96/192/288/384)"),
                    BotCommand(command="status", description="Статус NATS, БД и клиентов"),
                    BotCommand(command="pause", description="Тихий режим (только твой чат)"),
                    BotCommand(command="resume", description="Включить уведомления обратно"),
                    BotCommand(command="cancel", description="Отменить текущий ввод"),
                    BotCommand(command="help", description="Справка по командам"),
                ]
            )
        except Exception:
            logger.warning("Failed to register Telegram bot command menu; continuing startup.")

        try:
            await notifier.reconcile_alerts()
        except Exception:
            logger.exception("Initial Telegram alert reconciliation failed; continuing startup.")

        touch_heartbeat(heartbeat_path)
        hb_task = asyncio.create_task(_heartbeat_loop())
        reconcile_task = asyncio.create_task(_reconcile_loop())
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
        for bg_task in (reconcile_task, hb_task):
            if bg_task is not None:
                bg_task.cancel()
                await asyncio.gather(bg_task, return_exceptions=True)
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
