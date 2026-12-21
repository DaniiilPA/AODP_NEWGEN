"""Handlers for ``/orders`` management (by 5 cities & outbid) and manual ``/watch``."""

from __future__ import annotations

import html
import math
import uuid
from typing import Any

from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardMarkup, Message
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.exceptions import AppException
from app.core.tg_formatting import (
    ROYAL_CITIES,
    FormattedTrackedOrder,
    format_order_detail,
    format_orders_page,
    format_silver,
    resolve_city_name,
    resolve_item_label,
)
from app.infra.nats_bus import EventBus
from app.repositories.catalog_repo import CatalogRepository
from app.repositories.market_repo import MarketRepository
from app.repositories.tracking_repo import TrackingRepository
from app.schemas.tracking import IgnoredItemCreate, TrackedOrderCreate, TrackedOrderUpdate
from app.services.market_service import MarketService
from app.services.order_watcher_service import TrackedOrderService
from app.workers.tg.callbacks import OrderItemCB, OrdersNavCB, WatchCB
from app.workers.tg.keyboards import (
    build_order_detail_keyboard,
    build_orders_list_keyboard,
    build_orders_menu_keyboard,
    build_watch_cities_keyboard,
    build_watch_items_keyboard,
    build_watch_side_keyboard,
)

PAGE_SIZE = 8


async def _safe_edit(
    callback: CallbackQuery,
    text: str,
    *,
    reply_markup: InlineKeyboardMarkup | None = None,
) -> None:
    if not isinstance(callback.message, Message):
        return
    try:
        await callback.message.edit_text(text, parse_mode="HTML", reply_markup=reply_markup)
    except TelegramBadRequest as exc:
        err = str(exc).lower()
        if "message is not modified" in err or "message to edit not found" in err:
            return
        raise


class WatchState(StatesGroup):
    """FSM states for manual ``/watch`` fallback."""

    waiting_price = State()


def build_orders_router(
    *,
    session_factory: async_sessionmaker[AsyncSession],
    event_bus: EventBus,
) -> Router:
    """Create router handling ``/orders``, ignore controls, and ``/watch``."""
    router = Router(name="orders")

    async def _render_menu_data() -> tuple[str, Any]:
        async with session_factory() as session:
            repo = TrackingRepository(session)
            counts = await repo.count_by_status()
            rows = await repo.list_orders()
        royal_ids = {loc_id for loc_id, _ in ROYAL_CITIES}
        extra_ids = {row.location_id for row in rows if row.status != "done" and row.location_id not in royal_ids}
        outbid_count = counts.get("outbid", 0)
        text = (
            "<b>📦 Управление ордерами</b>\n"
            f"🟢 Active: {counts.get('active', 0)} · 🔴 Outbid: {outbid_count} · 🚫 Ignored: {counts.get('ignored', 0)}\n\n"
            "Выбери перебитые или город:"
        )
        return text, build_orders_menu_keyboard(outbid_count=outbid_count, extra_location_ids=extra_ids)

    async def _to_formatted(session: AsyncSession, rows: list[Any]) -> list[FormattedTrackedOrder]:
        catalog = CatalogRepository(session)
        items_map = await catalog.get_items_by_unique_names([r.item_id for r in rows])
        locs_map = await catalog.get_locations_by_ids([r.location_id for r in rows])
        result: list[FormattedTrackedOrder] = []
        for r in rows:
            it = items_map.get(r.item_id)
            loc = locs_map.get(r.location_id)
            result.append(
                FormattedTrackedOrder(
                    item_id=r.item_id,
                    item_label=resolve_item_label(r.item_id, it.name_ru if it else None, it.name_en if it else None),
                    location_name=resolve_city_name(r.location_id, loc.name if loc else None),
                    auction_type=r.auction_type,
                    quality=r.quality,
                    my_price=r.my_price,
                    my_amount=r.my_amount,
                    character_name=r.character_name,
                    status=r.status,
                    outbid_count=r.outbid_count,
                    last_notified_price=r.last_notified_price,
                )
            )
        return result

    @router.message(Command("orders"))
    async def cmd_orders(message: Message) -> None:
        text, kb = await _render_menu_data()
        await message.answer(text, parse_mode="HTML", reply_markup=kb)

    @router.callback_query(OrdersNavCB.filter(F.view == "menu"))
    async def on_menu(callback: CallbackQuery) -> None:
        text, kb = await _render_menu_data()
        await _safe_edit(callback, text, reply_markup=kb)
        await callback.answer()

    @router.callback_query(OrdersNavCB.filter(F.view.in_(("outbid", "city"))))
    async def on_list(callback: CallbackQuery, callback_data: OrdersNavCB) -> None:
        async with session_factory() as session:
            repo = TrackingRepository(session)
            if callback_data.view == "outbid":
                rows = await repo.list_orders(status="outbid")
                rows.sort(key=lambda r: (r.location_id, r.item_id))
                title = f"🔴 Перебитые ордера ({len(rows)})"
                group_by_city = True
            else:
                all_city = await repo.list_orders(location_id=callback_data.loc)
                rows = [r for r in all_city if r.status != "done"]
                title = f"📍 {resolve_city_name(callback_data.loc)} ({len(rows)})"
                group_by_city = False

            total_pages = max(1, math.ceil(len(rows) / PAGE_SIZE))
            page = min(max(0, callback_data.page), total_pages - 1)
            page_rows = rows[page * PAGE_SIZE : (page + 1) * PAGE_SIZE]
            formatted = await _to_formatted(session, page_rows)

        text = format_orders_page(
            title=title,
            orders=formatted,
            page=page,
            total_pages=total_pages,
            group_by_city=group_by_city,
        )
        btn_items = [
            (r.id, f"{'BUY' if r.auction_type == 'request' else 'SELL'} {f.item_label} ({format_silver(r.my_price)})")
            for r, f in zip(page_rows, formatted, strict=True)
        ]
        kb = build_orders_list_keyboard(
            items=btn_items,
            view=callback_data.view,
            loc=callback_data.loc,
            page=page,
            total_pages=total_pages,
        )
        await _safe_edit(callback, text, reply_markup=kb)
        await callback.answer()

    @router.callback_query(OrderItemCB.filter(F.action == "view"))
    async def on_order_view(callback: CallbackQuery, callback_data: OrderItemCB) -> None:
        try:
            tracked_id = uuid.UUID(hex=callback_data.tid)
        except ValueError:
            await callback.answer("Некорректный ID", show_alert=True)
            return
        async with session_factory() as session:
            row = await TrackingRepository(session).get_by_id(tracked_id)
            if row is None:
                await callback.answer("Ордер не найден", show_alert=True)
                return
            formatted = (await _to_formatted(session, [row]))[0]
        await _safe_edit(
            callback,
            format_order_detail(formatted),
            reply_markup=build_order_detail_keyboard(tracked_id=row.id, status=row.status),
        )
        await callback.answer()

    @router.callback_query(OrderItemCB.filter(F.action.in_(("ig", "unig", "igi", "dn"))))
    async def on_order_action(callback: CallbackQuery, callback_data: OrderItemCB) -> None:
        try:
            tracked_id = uuid.UUID(hex=callback_data.tid)
        except ValueError:
            await callback.answer("Некорректный ID", show_alert=True)
            return

        resolved_events = []
        answer_msg = "Готово"
        async with session_factory() as session:
            repo = TrackingRepository(session)
            service = TrackedOrderService(repo, event_bus)
            try:
                if callback_data.action == "ig":
                    updated, resolved = await service.update_order(tracked_id, TrackedOrderUpdate(status="ignored"))
                    if resolved:
                        resolved_events.append(resolved)
                    answer_msg = "🚫 Выкинут из отслежки"
                elif callback_data.action == "unig":
                    updated, _ = await service.update_order(tracked_id, TrackedOrderUpdate(status="active"))
                    answer_msg = "▶️ Возвращён в отслежку"
                elif callback_data.action == "igi":
                    existing = await service.get_order(tracked_id)
                    await service.add_ignored_item(IgnoredItemCreate(item_id=existing.item_id, location_id=""))
                    updated, resolved = await service.update_order(tracked_id, TrackedOrderUpdate(status="ignored"))
                    if resolved:
                        resolved_events.append(resolved)
                    answer_msg = "🚫 Предмет добавлен в чёрный список"
                else:
                    updated, resolved = await service.update_order(tracked_id, TrackedOrderUpdate(status="done"))
                    if resolved:
                        resolved_events.append(resolved)
                    answer_msg = "🗑 Завершён"
            except AppException as exc:
                await callback.answer(str(exc)[:180], show_alert=True)
                return

            await session.commit()
            row = await repo.get_by_id(updated.id)
            formatted = (await _to_formatted(session, [row]))[0] if row is not None else None

        await service.notify_changed(f"tg_{callback_data.action}")
        if resolved_events:
            await service.notify_resolved(resolved_events)
        if formatted is not None:
            await _safe_edit(
                callback,
                format_order_detail(formatted),
                reply_markup=build_order_detail_keyboard(tracked_id=updated.id, status=updated.status),
            )
        await callback.answer(answer_msg)

    # --- Manual /watch fallback ---

    @router.message(Command("watch"))
    async def cmd_watch(message: Message, state: FSMContext) -> None:
        parts = (message.text or "").split(maxsplit=1)
        if len(parts) < 2 or not parts[1].strip():
            await message.answer(
                "Использование: <code>/watch T5_RELIC</code> или <code>/watch руна</code>", parse_mode="HTML"
            )
            return
        query = parts[1].strip()
        async with session_factory() as session:
            items = await CatalogRepository(session).search_items(query, limit=8)
        if not items:
            await message.answer("Ничего не нашёл в справочнике предметов.")
            return
        await state.clear()
        await state.update_data(watch_candidates=[it.unique_name for it in items])
        btn_items = [
            (str(idx), resolve_item_label(it.unique_name, it.name_ru, it.name_en)) for idx, it in enumerate(items)
        ]
        await message.answer(
            "Выбери предмет:",
            reply_markup=build_watch_items_keyboard(btn_items),
        )

    @router.callback_query(WatchCB.filter(F.step == "item"))
    async def on_watch_item(callback: CallbackQuery, callback_data: WatchCB, state: FSMContext) -> None:
        data = await state.get_data()
        candidates: list[str] = list(data.get("watch_candidates", []))
        try:
            idx = int(callback_data.val)
            item_id = candidates[idx]
        except (ValueError, IndexError):
            await callback.answer("Список устарел, повтори /watch", show_alert=True)
            return
        await state.update_data(item_id=item_id)
        await _safe_edit(
            callback,
            f"Предмет: <code>{html.escape(item_id)}</code>\nВыбери город:",
            reply_markup=build_watch_cities_keyboard(),
        )
        await callback.answer()

    @router.callback_query(WatchCB.filter(F.step == "loc"))
    async def on_watch_loc(callback: CallbackQuery, callback_data: WatchCB, state: FSMContext) -> None:
        await state.update_data(location_id=callback_data.val)
        await _safe_edit(
            callback,
            f"Город: <b>{html.escape(resolve_city_name(callback_data.val))}</b>\nВыбери тип ордера:",
            reply_markup=build_watch_side_keyboard(),
        )
        await callback.answer()

    @router.callback_query(WatchCB.filter(F.step == "side"))
    async def on_watch_side(callback: CallbackQuery, callback_data: WatchCB, state: FSMContext) -> None:
        await state.update_data(auction_type=callback_data.val)
        data = await state.get_data()
        item_id = str(data.get("item_id", ""))
        loc_id = str(data.get("location_id", ""))
        hint = ""
        if item_id and loc_id:
            async with session_factory() as session:
                book = await MarketService(MarketRepository(session)).get_orderbook(
                    item_id=item_id,
                    location_id=loc_id,
                    quality=1,
                    limit=5,
                )
            buy_s = format_silver(book.best_buy) if book.best_buy is not None else "—"
            sell_s = format_silver(book.best_sell) if book.best_sell is not None else "—"
            hint = f"\nСейчас в БД: Buy <code>{buy_s}</code> / Sell <code>{sell_s}</code>"
        await state.set_state(WatchState.waiting_price)
        await _safe_edit(
            callback,
            f"Введи свою цену (качество Normal, целое число, /cancel для отмены):{hint}",
        )
        await callback.answer()

    @router.message(WatchState.waiting_price, F.text.casefold().in_(("/cancel", "отмена")))
    async def on_watch_cancel(message: Message, state: FSMContext) -> None:
        await state.clear()
        await message.answer("Отменено.")

    @router.message(WatchState.waiting_price, ~F.text.startswith("/"))
    async def on_watch_price(message: Message, state: FSMContext) -> None:
        raw = (message.text or "").replace(" ", "").replace("_", "").strip()
        try:
            my_price = int(raw)
        except ValueError:
            await message.answer("Введи целое число > 0 или /cancel.")
            return
        if my_price <= 0 or my_price > 9_223_372_036_854_775_807:
            await message.answer("Цена должна быть от 1 до 9 223 372 036 854 775 807.")
            return

        data = await state.get_data()
        await state.clear()
        item_id = str(data.get("item_id", ""))
        loc_id = str(data.get("location_id", ""))
        auction_type = str(data.get("auction_type", "request"))
        if not item_id or not loc_id:
            await message.answer("Сессия /watch истекла. Запусти команду заново.")
            return

        async with session_factory() as session:
            service = TrackedOrderService(TrackingRepository(session), event_bus)
            try:
                created = await service.create_order(
                    TrackedOrderCreate(
                        item_id=item_id,
                        location_id=loc_id,
                        quality=1,
                        auction_type=auction_type,  # type: ignore[arg-type]
                        my_price=my_price,
                    )
                )
            except AppException as exc:
                await message.answer(f"Ошибка: {exc}")
                return
            await session.commit()
        await service.notify_changed("tg_watch_created")
        side_s = "BUY" if created.auction_type == "request" else "SELL"
        await message.answer(
            f"✅ Добавлен <b>{side_s}</b> <code>{html.escape(created.item_id)}</code> "
            f"в <b>{html.escape(resolve_city_name(created.location_id))}</b> "
            f"по <code>{format_silver(created.my_price)}</code>.",
            parse_mode="HTML",
        )

    return router
