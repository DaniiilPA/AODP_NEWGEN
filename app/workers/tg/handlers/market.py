"""Handlers for ``/start``, ``/help``, ``/status``, ``/book``, ``/pause``, and ``/resume``."""

from __future__ import annotations

import re
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta

from aiogram import Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.tg_formatting import (
    EXTRA_CITIES,
    ROYAL_CITIES,
    FormattedBookRow,
    FormattedHeartbeat,
    format_item_button_label,
    format_orderbook_card,
    format_status_card,
    resolve_item_label,
)
from app.infra.nats_bus import EventBus
from app.repositories.catalog_repo import CatalogRepository
from app.repositories.market_repo import MarketRepository
from app.repositories.tracking_repo import TrackingRepository
from app.services.market_service import MarketService
from app.workers.tg.callbacks import BookCB
from app.workers.tg.fsm import clear_input_state
from app.workers.tg.keyboards import build_book_items_keyboard

HELP_TEXT = (
    "<b>Albion Market Bot</b>\n\n"
    "Команды:\n"
    "• /orders — управление ордерами (перебитые + города)\n"
    "• /ignored — чёрный список предметов\n"
    "• /status — состояние NATS, БД и клиентов <code>-i</code>\n"
    "• /book &lt;предмет&gt; — быстрый стакан по городам\n"
    "• /watch &lt;предмет&gt; — вручную добавить ордер\n"
    "• /pause — тихий режим (только для твоего чата)\n"
    "• /resume — включить уведомления обратно"
)

ALL_BOOK_CITIES: tuple[tuple[str, str], ...] = (*ROYAL_CITIES, *EXTRA_CITIES)
_MAX_BOOK_PICKERS = 10
_RAW_ITEM_ID_RE = re.compile(r"^[A-Za-z0-9_@]+$")


def _oldest_order_ts(timestamps: Sequence[datetime]) -> datetime | None:
    return min(timestamps) if timestamps else None


def build_market_router(
    *,
    session_factory: async_sessionmaker[AsyncSession],
    event_bus: EventBus | None = None,
) -> Router:
    """Create router handling utility, market snapshot, and personal pause commands."""
    router = Router(name="market")

    async def _render_book_text(item_id: str, item_label: str) -> str:
        now = datetime.now(UTC)
        async with session_factory() as session:
            market_service = MarketService(MarketRepository(session))
            rows: list[FormattedBookRow] = []
            for loc_id, city_name in ALL_BOOK_CITIES:
                book = await market_service.get_orderbook(
                    item_id=item_id, location_id=loc_id, quality=1, limit=5, now=now
                )
                label = city_name
                best_buy = book.best_buy
                best_sell = book.best_sell
                buy_qual = book.buy_orders[0].quality if book.buy_orders else None
                sell_qual = book.sell_orders[0].quality if book.sell_orders else None
                timestamps: list[datetime] = []
                if book.buy_orders:
                    timestamps.append(book.buy_orders[0].updated_at)
                if book.sell_orders:
                    timestamps.append(book.sell_orders[0].updated_at)

                used_fallback = False
                if best_buy is None or best_sell is None:
                    fallback_book = await market_service.get_orderbook(
                        item_id=item_id, location_id=loc_id, quality=None, limit=5, now=now
                    )
                    if best_buy is None and fallback_book.buy_orders:
                        best_buy = fallback_book.best_buy
                        buy_qual = fallback_book.buy_orders[0].quality
                        timestamps.append(fallback_book.buy_orders[0].updated_at)
                        used_fallback = True
                    if best_sell is None and fallback_book.sell_orders:
                        best_sell = fallback_book.best_sell
                        sell_qual = fallback_book.sell_orders[0].quality
                        timestamps.append(fallback_book.sell_orders[0].updated_at)
                        used_fallback = True

                if used_fallback:
                    label = f"{city_name} [все кач.]"
                spread = (
                    (best_sell - best_buy)
                    if (best_sell is not None and best_buy is not None and buy_qual == sell_qual)
                    else None
                )
                rows.append(
                    FormattedBookRow(
                        location_name=label,
                        best_buy=best_buy,
                        best_sell=best_sell,
                        spread=spread,
                        updated_at=_oldest_order_ts(timestamps),
                    )
                )
        return format_orderbook_card(item_label=item_label, rows=rows, now=now)

    @router.message(Command("start", "help"))
    async def cmd_help(message: Message, state: FSMContext) -> None:
        await clear_input_state(state)
        await message.answer(HELP_TEXT, parse_mode="HTML")

    @router.message(Command("pause"))
    async def cmd_pause(message: Message, state: FSMContext) -> None:
        await clear_input_state(state)
        now = datetime.now(UTC)
        async with session_factory() as session:
            await TrackingRepository(session).set_chat_paused(chat_id=message.chat.id, is_paused=True, now=now)
            await session.commit()
        await message.answer("🔕 Уведомления для этого чата поставлены на паузу. Напиши /resume чтобы вернуть.")

    @router.message(Command("resume"))
    async def cmd_resume(message: Message, state: FSMContext) -> None:
        await clear_input_state(state)
        now = datetime.now(UTC)
        async with session_factory() as session:
            repo = TrackingRepository(session)
            await repo.set_chat_paused(chat_id=message.chat.id, is_paused=False, now=now)
            counts = await repo.count_by_status()
            await session.commit()
        outbid_count = counts.get("outbid", 0)
        if outbid_count > 0:
            await message.answer(
                f"🔔 Уведомления снова включены. Сейчас перебито <b>{outbid_count}</b> ордеров — "
                "карточки придут в течение минуты (или открой /orders).",
                parse_mode="HTML",
            )
        else:
            await message.answer("🔔 Уведомления для этого чата снова включены.")

    @router.message(Command("status"))
    async def cmd_status(message: Message, state: FSMContext) -> None:
        await clear_input_state(state)
        now = datetime.now(UTC)
        since_5m = now - timedelta(minutes=5)
        since_60m = now - timedelta(minutes=60)
        async with session_factory() as session:
            market_repo = MarketRepository(session)
            tracking_repo = TrackingRepository(session)
            stats = await market_repo.get_fast_status_stats(now=now)
            orders_5m_by_src = await market_repo.count_recent_orders_by_source(since=since_5m)
            orders_60m_by_src = await market_repo.count_recent_orders_by_source(since=since_60m)
            tracked_counts = await tracking_repo.count_by_status()
            hb_rows = await tracking_repo.list_heartbeats()
            is_paused = await tracking_repo.is_chat_paused(message.chat.id)

        orders_5m = sum(orders_5m_by_src.values())
        orders_60m = sum(orders_60m_by_src.values())
        heartbeats = [
            FormattedHeartbeat(
                client_label=h.client_label,
                last_endpoint=h.last_endpoint,
                last_seen_at=h.last_seen_at,
                total_requests=h.total_requests,
            )
            for h in hb_rows
        ]
        nats_connected = event_bus.is_connected if event_bus is not None else None
        text = format_status_card(
            active_orders=stats.active_orders,
            total_orders=stats.total_orders,
            orders_5m=orders_5m,
            orders_60m=orders_60m,
            latest_order_updated_at=stats.latest_order_updated_at,
            latest_gold_price=stats.latest_gold_price,
            tracked_counts=tracked_counts,
            heartbeats=heartbeats,
            is_paused=is_paused,
            now=now,
            orders_5m_by_source=orders_5m_by_src,
            orders_60m_by_source=orders_60m_by_src,
            nats_connected=nats_connected,
        )
        await message.answer(text, parse_mode="HTML")

    @router.message(Command("book"))
    async def cmd_book(message: Message, state: FSMContext) -> None:
        await clear_input_state(state)
        parts = (message.text or "").split(maxsplit=1)
        if len(parts) < 2 or not parts[1].strip():
            await message.answer(
                "Использование: <code>/book T5_RELIC</code> или <code>/book душа</code>", parse_mode="HTML"
            )
            return
        query = parts[1].strip()
        async with session_factory() as session:
            items = await CatalogRepository(session).search_items(query, limit=9)

        exact_match = next((it for it in items if it.unique_name.upper() == query.upper()), None)
        if exact_match is not None:
            item_id = exact_match.unique_name
            item_label = resolve_item_label(item_id, exact_match.name_ru, exact_match.name_en)
            await message.answer(await _render_book_text(item_id, item_label), parse_mode="HTML")
            return

        if len(items) > 1:
            truncated = len(items) > 8
            display_items = items[:8]
            candidates = [
                (it.unique_name, resolve_item_label(it.unique_name, it.name_ru, it.name_en)) for it in display_items
            ]
            btn_labels = [
                (idx, format_item_button_label(it.unique_name, it.name_ru, it.name_en))
                for idx, it in enumerate(display_items)
            ]
            prompt = "Нашёл несколько предметов, выбери нужный:"
            if truncated:
                prompt += "\n<i>Показаны первые 8 — уточни запрос (напр. 6.2)</i>"
            sent = await message.answer(
                prompt,
                parse_mode="HTML",
                reply_markup=build_book_items_keyboard(btn_labels),
            )
            data = await state.get_data()
            by_msg: dict[str, list[tuple[str, str]]] = {
                str(k): [tuple(p) for p in v] for k, v in dict(data.get("book_candidates_by_msg", {})).items()
            }
            sent_msg_id = getattr(sent, "message_id", None)
            if isinstance(sent_msg_id, int):
                by_msg[str(sent_msg_id)] = candidates
                while len(by_msg) > _MAX_BOOK_PICKERS:
                    oldest_key = next(iter(by_msg))
                    by_msg.pop(oldest_key, None)
            await state.update_data(book_candidates=candidates, book_candidates_by_msg=by_msg)
            return

        if items:
            item_id = items[0].unique_name
            item_label = resolve_item_label(item_id, items[0].name_ru, items[0].name_en)
        elif _RAW_ITEM_ID_RE.fullmatch(query):
            item_id = query.upper()
            item_label = item_id
        else:
            await message.answer("Ничего не нашёл в справочнике предметов.")
            return
        await message.answer(await _render_book_text(item_id, item_label), parse_mode="HTML")

    @router.callback_query(BookCB.filter())
    async def on_book_select(callback: CallbackQuery, callback_data: BookCB, state: FSMContext) -> None:
        data = await state.get_data()
        by_msg = dict(data.get("book_candidates_by_msg", {}))
        raw_candidates = None
        if callback.message is not None:
            raw_candidates = by_msg.get(str(callback.message.message_id))
        if raw_candidates is None and not by_msg:
            raw_candidates = data.get("book_candidates", [])
        candidates: list[tuple[str, str]] = [tuple(pair) for pair in (raw_candidates or [])]
        if not (0 <= callback_data.idx < len(candidates)):
            await callback.answer("Список устарел, повтори /book", show_alert=True)
            return
        item_id, item_label = candidates[callback_data.idx]
        text = await _render_book_text(item_id, item_label)
        if isinstance(callback.message, Message):
            try:
                await callback.message.edit_text(text, parse_mode="HTML", reply_markup=None)
            except TelegramBadRequest as exc:
                err = str(exc).lower()
                if "message is not modified" not in err and "message to edit not found" not in err:
                    raise
        elif callback.message is not None and callback.bot is not None:
            await callback.bot.send_message(callback.message.chat.id, text, parse_mode="HTML")
        await callback.answer()

    return router
