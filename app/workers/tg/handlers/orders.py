"""Handlers for ``/orders``, ``/ignored`` blacklist management, and manual ``/watch``."""

from __future__ import annotations

import hashlib
import html
import math
import uuid
from datetime import UTC, datetime
from typing import Any

from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardMarkup, Message
from pydantic import ValidationError as PydanticValidationError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import settings
from app.core.exceptions import AppException
from app.core.normalization import normalize_location_id
from app.core.tg_formatting import (
    QUALITY_NAMES,
    ROYAL_CITIES,
    FormattedTrackedOrder,
    format_ignored_list,
    format_item_button_label,
    format_order_button_label,
    format_order_detail,
    format_orders_menu,
    format_orders_page,
    format_silver,
    resolve_city_name,
    resolve_item_label,
)
from app.infra.nats_bus import EventBus
from app.repositories.catalog_repo import CatalogRepository
from app.repositories.market_repo import MarketRepository
from app.repositories.tracking_repo import TrackingRepository
from app.schemas.events import TrackedResolvedEvent
from app.schemas.tracking import IgnoredItemCreate, TrackedOrderCreate, TrackedOrderUpdate
from app.services.market_service import MarketService
from app.services.order_watcher_service import TrackedOrderService
from app.workers.tg.callbacks import IgnoredCB, OrderItemCB, OrdersNavCB, WatchCB
from app.workers.tg.fsm import clear_input_state, parse_silver_input
from app.workers.tg.keyboards import (
    build_ignored_keyboard,
    build_order_detail_keyboard,
    build_orders_list_keyboard,
    build_orders_menu_keyboard,
    build_watch_cities_keyboard,
    build_watch_items_keyboard,
    build_watch_quality_keyboard,
    build_watch_side_keyboard,
)

PAGE_SIZE = 8
_MENU_PREVIEW_LIMIT = 20
_MAX_IGNORED_PICKERS = 10
_STATUS_SORT_ORDER: dict[str, int] = {"outbid": 0, "active": 1, "paused": 2, "ignored": 3}


def _unpack_orders_back(raw: object) -> tuple[str, str, int]:
    if isinstance(raw, (list, tuple)) and len(raw) == 3:
        view, loc, page = raw
        if isinstance(view, str) and isinstance(loc, str) and isinstance(page, int):
            return view, loc, page
    return "menu", "", 0


async def _safe_edit(
    callback: CallbackQuery,
    text: str,
    *,
    reply_markup: InlineKeyboardMarkup | None = None,
) -> bool:
    if isinstance(callback.message, Message):
        try:
            await callback.message.edit_text(text, parse_mode="HTML", reply_markup=reply_markup)
            return True
        except TelegramBadRequest as exc:
            err = str(exc).lower()
            if "message is not modified" in err:
                return True
            if "message to edit not found" in err:
                if callback.bot is not None:
                    await callback.bot.send_message(
                        callback.message.chat.id, text, parse_mode="HTML", reply_markup=reply_markup
                    )
                    return True
                return False
            raise
    if callback.message is not None and callback.bot is not None:
        await callback.bot.send_message(callback.message.chat.id, text, parse_mode="HTML", reply_markup=reply_markup)
        return True
    return False


class WatchState(StatesGroup):
    """FSM states for manual ``/watch`` fallback."""

    waiting_price = State()


def build_orders_router(
    *,
    session_factory: async_sessionmaker[AsyncSession],
    event_bus: EventBus,
) -> Router:
    """Create router handling ``/orders``, ``/ignored``, ignore controls, and ``/watch``."""
    router = Router(name="orders")

    async def _render_menu_data() -> tuple[str, Any]:
        royal_ids = {loc_id for loc_id, _ in ROYAL_CITIES}
        async with session_factory() as session:
            repo = TrackingRepository(session)
            counts = await repo.count_by_status()
            active_locs = await repo.list_active_location_ids()
            active_rows = await repo.list_active_for_cache()
            extra_ids = [loc_id for loc_id in active_locs if loc_id not in royal_ids]
            all_loc_ids = list({*active_locs, *(r.location_id for r in active_rows)})
            locs_map = await CatalogRepository(session).get_locations_by_ids(all_loc_ids) if all_loc_ids else {}
            city_name_by_id = {
                loc_id: resolve_city_name(loc_id, locs_map[loc_id].name if loc_id in locs_map else None)
                for loc_id in all_loc_ids
            }
            city_counts: dict[str, int] = {}
            for r in active_rows:
                city_counts[r.location_id] = city_counts.get(r.location_id, 0) + 1
            active_rows.sort(
                key=lambda r: (
                    city_name_by_id.get(r.location_id, r.location_id),
                    _STATUS_SORT_ORDER.get(r.status, 9),
                    r.item_id,
                    r.auction_type,
                    r.id,
                )
            )
            preview_rows = active_rows[:_MENU_PREVIEW_LIMIT]
            formatted_preview = await _to_formatted(session, preview_rows) if preview_rows else []
        extra_locations = [(loc_id, city_name_by_id[loc_id]) for loc_id in extra_ids]
        outbid_count = counts.get("outbid", 0)
        text = format_orders_menu(
            active_count=counts.get("active", 0),
            outbid_count=outbid_count,
            ignored_count=counts.get("ignored", 0),
            active_orders=formatted_preview,
            total_active_orders=len(active_rows),
        )
        return text, build_orders_menu_keyboard(
            outbid_count=outbid_count,
            active_total_count=len(active_rows),
            city_counts=city_counts,
            extra_locations=extra_locations,
        )

    def _ignored_entry_key(item_id: str, location_id: str) -> str:
        return hashlib.sha256(f"{item_id}\x00{location_id}".encode()).hexdigest()[:10]

    async def _render_ignored_view(
        *,
        page: int = 0,
    ) -> tuple[str, InlineKeyboardMarkup | None, list[tuple[str, str]]]:
        async with session_factory() as session:
            repo = TrackingRepository(session)
            rows = await repo.list_ignored_items()
            catalog = CatalogRepository(session)
            items_map = await catalog.get_items_by_unique_names([r.item_id for r in rows]) if rows else {}
            loc_ids = [r.location_id for r in rows if r.location_id]
            locs_map = await catalog.get_locations_by_ids(loc_ids) if loc_ids else {}

        candidates = [(r.item_id, r.location_id) for r in rows]
        total_pages = max(1, math.ceil(len(rows) / PAGE_SIZE))
        safe_page = min(max(0, page), total_pages - 1)
        start = safe_page * PAGE_SIZE
        page_rows = rows[start : start + PAGE_SIZE]

        formatted: list[tuple[str, str, str]] = []
        buttons: list[tuple[int, str, str]] = []
        for offset, r in enumerate(page_rows):
            idx = start + offset
            it = items_map.get(r.item_id)
            item_label = resolve_item_label(r.item_id, it.name_ru if it else None, it.name_en if it else None)
            loc_name = (
                resolve_city_name(r.location_id, locs_map[r.location_id].name if r.location_id in locs_map else None)
                if r.location_id
                else ""
            )
            formatted.append((item_label, loc_name, r.item_id))
            short_loc = loc_name if loc_name else "Все"
            suffix = f" ({short_loc})"
            btn_name = format_item_button_label(
                r.item_id,
                it.name_ru if it else None,
                it.name_en if it else None,
                max_len=max(10, 38 - len(suffix)),
            )
            buttons.append((idx, f"{btn_name}{suffix}", _ignored_entry_key(r.item_id, r.location_id)))
        text = format_ignored_list(formatted)
        if total_pages > 1:
            text += f"\n\n<i>Стр. {safe_page + 1} / {total_pages}</i>"
        kb = build_ignored_keyboard(buttons, page=safe_page, total_pages=total_pages) if buttons else None
        return text, kb, candidates

    async def _store_ignored_candidates(
        state: FSMContext,
        candidates: list[tuple[str, str]],
        message_id: int | None,
    ) -> None:
        data = await state.get_data()
        by_msg: dict[str, list[tuple[str, str]]] = {
            str(k): [tuple(p) for p in v] for k, v in dict(data.get("ignored_candidates_by_msg", {})).items()
        }
        if isinstance(message_id, int):
            by_msg[str(message_id)] = candidates
            while len(by_msg) > _MAX_IGNORED_PICKERS:
                oldest_key = next(iter(by_msg))
                by_msg.pop(oldest_key, None)
        await state.update_data(ignored_candidates=candidates, ignored_candidates_by_msg=by_msg)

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
                    alert_dismissed=r.alert_dismissed,
                )
            )
        return result

    @router.message(Command("cancel"))
    @router.message(F.text.casefold() == "отмена")
    async def cmd_cancel(message: Message, state: FSMContext) -> None:
        current_state = await state.get_state()
        data = await state.get_data()
        had_active = current_state is not None or any(
            k in data
            for k in (
                "tracked_id",
                "original_price",
                "watch_candidates",
                "item_id",
                "location_id",
                "auction_type",
                "quality",
            )
        )
        await clear_input_state(state)
        await message.answer("Отменено." if had_active else "Нет активного ввода.")

    @router.message(Command("orders"))
    async def cmd_orders(message: Message, state: FSMContext) -> None:
        await clear_input_state(state)
        text, kb = await _render_menu_data()
        await message.answer(text, parse_mode="HTML", reply_markup=kb)

    @router.message(Command("ignored"))
    async def cmd_ignored(message: Message, state: FSMContext) -> None:
        await clear_input_state(state)
        text, kb, candidates = await _render_ignored_view(page=0)
        sent = await message.answer(text, parse_mode="HTML", reply_markup=kb)
        await _store_ignored_candidates(state, candidates, getattr(sent, "message_id", None))

    @router.callback_query(IgnoredCB.filter(F.action == "pg"))
    async def on_ignored_page(callback: CallbackQuery, callback_data: IgnoredCB, state: FSMContext) -> None:
        text, kb, candidates = await _render_ignored_view(page=callback_data.page)
        await _safe_edit(callback, text, reply_markup=kb)
        msg_id = callback.message.message_id if callback.message is not None else None
        await _store_ignored_candidates(state, candidates, msg_id)
        await callback.answer()

    @router.callback_query(IgnoredCB.filter(F.action == "rm"))
    async def on_ignored_remove(callback: CallbackQuery, callback_data: IgnoredCB, state: FSMContext) -> None:
        data = await state.get_data()
        by_msg = dict(data.get("ignored_candidates_by_msg", {}))
        raw_candidates = None
        msg_id = callback.message.message_id if callback.message is not None else None
        if msg_id is not None:
            raw_candidates = by_msg.get(str(msg_id))
        if raw_candidates is None and not by_msg:
            raw_candidates = data.get("ignored_candidates", [])
        if raw_candidates is None:
            await callback.answer("Список устарел, повтори /ignored", show_alert=True)
            return
        candidates: list[tuple[str, str]] = [tuple(pair) for pair in raw_candidates]
        if callback_data.key:
            matched = next(
                ((iid, loc) for iid, loc in candidates if _ignored_entry_key(iid, loc) == callback_data.key),
                None,
            )
            if matched is None:
                await callback.answer("Уже убрано из ЧС", show_alert=False)
                return
            item_id, location_id = matched
        else:
            if not (0 <= callback_data.idx < len(candidates)):
                await callback.answer("Список устарел, повтори /ignored", show_alert=True)
                return
            item_id, location_id = candidates[callback_data.idx]
        async with session_factory() as session:
            service = TrackedOrderService(TrackingRepository(session), event_bus)
            try:
                reactivated = await service.remove_ignored_item(item_id=item_id, location_id=location_id)
            except AppException as exc:
                await callback.answer(str(exc)[:180], show_alert=True)
                return
            await session.commit()
        await service.notify_changed("ignored_item_removed")
        text, kb, new_candidates = await _render_ignored_view(page=callback_data.page)
        await _safe_edit(callback, text, reply_markup=kb)
        await _store_ignored_candidates(state, new_candidates, msg_id)
        if reactivated > 0:
            await callback.answer(f"✅ Убрано из ЧС (возвращено ордеров: {reactivated})")
        else:
            await callback.answer("✅ Убрано из чёрного списка")

    @router.callback_query(OrdersNavCB.filter(F.view == "menu"))
    async def on_menu(callback: CallbackQuery, state: FSMContext) -> None:
        await clear_input_state(state)
        text, kb = await _render_menu_data()
        await _safe_edit(callback, text, reply_markup=kb)
        await callback.answer()

    @router.callback_query(OrdersNavCB.filter(F.view.in_(("outbid", "all", "city"))))
    async def on_list(callback: CallbackQuery, callback_data: OrdersNavCB, state: FSMContext) -> None:
        await clear_input_state(state)
        async with session_factory() as session:
            repo = TrackingRepository(session)
            if callback_data.view == "outbid":
                rows = await repo.list_orders(status="outbid")
                rows.sort(key=lambda r: (r.location_id, r.item_id))
                title = f"🔴 Перебитые ордера ({len(rows)})"
                group_by_city = True
            elif callback_data.view == "all":
                rows = await repo.list_active_for_cache()
                loc_ids = list({r.location_id for r in rows})
                locs_map = await CatalogRepository(session).get_locations_by_ids(loc_ids) if loc_ids else {}
                rows.sort(
                    key=lambda r: (
                        resolve_city_name(
                            r.location_id, locs_map[r.location_id].name if r.location_id in locs_map else None
                        ),
                        _STATUS_SORT_ORDER.get(r.status, 9),
                        r.item_id,
                        r.auction_type,
                        r.id,
                    )
                )
                title = f"📋 Все активные ордера ({len(rows)})"
                group_by_city = True
            else:
                all_city = await repo.list_orders(location_id=callback_data.loc)
                rows = [r for r in all_city if r.status != "done"]
                rows.sort(key=lambda r: (_STATUS_SORT_ORDER.get(r.status, 9), r.item_id, r.auction_type, r.id))
                loc_row = await CatalogRepository(session).get_location_by_id(callback_data.loc)
                city_label = resolve_city_name(callback_data.loc, loc_row.name if loc_row else None)
                title = f"📍 {city_label} ({len(rows)})"
                group_by_city = False

            total_pages = max(1, math.ceil(len(rows) / PAGE_SIZE))
            page = min(max(0, callback_data.page), total_pages - 1)
            page_rows = rows[page * PAGE_SIZE : (page + 1) * PAGE_SIZE]
            formatted = await _to_formatted(session, page_rows)

        await state.update_data(orders_back=(callback_data.view, callback_data.loc, page))
        text = format_orders_page(
            title=title,
            orders=formatted,
            page=page,
            total_pages=total_pages,
            group_by_city=group_by_city,
        )
        btn_items = [
            (
                r.id,
                format_order_button_label(
                    status=r.status,
                    auction_type=r.auction_type,
                    item_label=f.item_label,
                    my_price=r.my_price,
                    item_id=r.item_id,
                    alert_dismissed=r.alert_dismissed,
                ),
            )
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
    async def on_order_view(callback: CallbackQuery, callback_data: OrderItemCB, state: FSMContext) -> None:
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
        back_view, back_loc, back_page = _unpack_orders_back((await state.get_data()).get("orders_back"))
        await _safe_edit(
            callback,
            format_order_detail(formatted),
            reply_markup=build_order_detail_keyboard(
                tracked_id=row.id,
                status=row.status,
                back_view=back_view,
                back_loc=back_loc,
                back_page=back_page,
            ),
        )
        await callback.answer()

    @router.callback_query(OrderItemCB.filter(F.action.in_(("ig", "unig", "igi", "igc", "dn"))))
    async def on_order_action(callback: CallbackQuery, callback_data: OrderItemCB, state: FSMContext) -> None:
        await clear_input_state(state)
        try:
            tracked_id = uuid.UUID(hex=callback_data.tid)
        except ValueError:
            await callback.answer("Некорректный ID", show_alert=True)
            return

        resolved_events: list[TrackedResolvedEvent] = []
        answer_msg = "Готово"
        show_alert = False
        async with session_factory() as session:
            repo = TrackingRepository(session)
            row = await repo.get_by_id_for_update(tracked_id)
            if row is None:
                await callback.answer("Ордер не найден", show_alert=True)
                return
            service = TrackedOrderService(repo, event_bus)
            try:
                if callback_data.action == "ig":
                    if row.status in ("done", "ignored"):
                        await callback.answer("Ордер уже закрыт или игнорируется", show_alert=True)
                        return
                    updated, resolved = await service.update_order(tracked_id, TrackedOrderUpdate(status="ignored"))
                    if resolved:
                        resolved_events.append(resolved)
                    answer_msg = "🚫 Выкинут из отслежки"
                elif callback_data.action == "unig":
                    if row.status == "done":
                        await callback.answer("Ордер уже завершён — нельзя вернуть", show_alert=True)
                        return
                    if row.status == "active":
                        await callback.answer("Ордер уже активен")
                        return
                    if row.status == "outbid":
                        await callback.answer("Ордер уже отслеживается (перебит)", show_alert=True)
                        return
                    updated, resolved = await service.update_order(tracked_id, TrackedOrderUpdate(status="active"))
                    if resolved:
                        resolved_events.append(resolved)
                    if await repo.is_item_ignored(item_id=row.item_id, location_id=row.location_id):
                        answer_msg = "▶️ Возвращён, но предмет всё ещё в /ignored — после перестановки в игре снова станет ignored"
                        show_alert = True
                    else:
                        answer_msg = "▶️ Возвращён в отслежку"
                elif callback_data.action == "igc":
                    _, cascade_resolved = await service.add_ignored_item(
                        IgnoredItemCreate(item_id=row.item_id, location_id=row.location_id)
                    )
                    resolved_events.extend(cascade_resolved)
                    updated = await service.get_order(tracked_id)
                    answer_msg = f"🚫 Предмет в ЧС для этого города (скрыто: {len(cascade_resolved)})"
                elif callback_data.action == "igi":
                    _, cascade_resolved = await service.add_ignored_item(
                        IgnoredItemCreate(item_id=row.item_id, location_id="")
                    )
                    resolved_events.extend(cascade_resolved)
                    updated = await service.get_order(tracked_id)
                    answer_msg = f"🚫 Предмет добавлен в ЧС везде (скрыто: {len(cascade_resolved)})"
                else:
                    if row.status == "done":
                        await callback.answer("Ордер уже завершён", show_alert=True)
                        return
                    updated, resolved = await service.update_order(tracked_id, TrackedOrderUpdate(status="done"))
                    if resolved:
                        resolved_events.append(resolved)
                    answer_msg = "🗑 Завершён"
            except AppException as exc:
                await callback.answer(str(exc)[:180], show_alert=True)
                return

            await session.commit()
            refreshed = await repo.get_by_id(updated.id)
            formatted = (await _to_formatted(session, [refreshed]))[0] if refreshed is not None else None

        if resolved_events:
            await service.notify_resolved(resolved_events)
        await service.notify_changed(f"tg_{callback_data.action}")
        if formatted is not None:
            back_view, back_loc, back_page = _unpack_orders_back((await state.get_data()).get("orders_back"))
            await _safe_edit(
                callback,
                format_order_detail(formatted),
                reply_markup=build_order_detail_keyboard(
                    tracked_id=updated.id,
                    status=updated.status,
                    back_view=back_view,
                    back_loc=back_loc,
                    back_page=back_page,
                ),
            )
        await callback.answer(answer_msg, show_alert=show_alert)

    # --- Manual /watch fallback ---

    @router.message(Command("watch"))
    async def cmd_watch(message: Message, state: FSMContext) -> None:
        await clear_input_state(state)
        parts = (message.text or "").split(maxsplit=1)
        if len(parts) < 2 or not parts[1].strip():
            await message.answer(
                "Использование: <code>/watch T5_RELIC</code> или <code>/watch куртка 6.3</code>", parse_mode="HTML"
            )
            return
        query = parts[1].strip()
        async with session_factory() as session:
            items = await CatalogRepository(session).search_items(query, limit=9)
        if not items:
            await message.answer("Ничего не нашёл в справочнике предметов.")
            return
        if len(items) == 1:
            single = items[0]
            await state.update_data(item_id=single.unique_name)
            await message.answer(
                f"Предмет: <code>{html.escape(single.unique_name)}</code>\nВыбери город:",
                parse_mode="HTML",
                reply_markup=build_watch_cities_keyboard(),
            )
            return
        truncated = len(items) > 8
        display_items = items[:8]
        await state.update_data(watch_candidates=[it.unique_name for it in display_items])
        btn_items = [
            (str(idx), format_item_button_label(it.unique_name, it.name_ru, it.name_en))
            for idx, it in enumerate(display_items)
        ]
        prompt = "Выбери предмет:"
        if truncated:
            prompt += "\n<i>Показаны первые 8 — уточни запрос (напр. 6.2)</i>"
        await message.answer(
            prompt,
            parse_mode="HTML",
            reply_markup=build_watch_items_keyboard(btn_items),
        )

    @router.callback_query(WatchCB.filter(F.step == "item"))
    async def on_watch_item(callback: CallbackQuery, callback_data: WatchCB, state: FSMContext) -> None:
        data = await state.get_data()
        candidates: list[str] = list(data.get("watch_candidates", []))
        try:
            idx = int(callback_data.val)
        except ValueError:
            await callback.answer("Список устарел, повтори /watch", show_alert=True)
            return
        if not (0 <= idx < len(candidates)):
            await callback.answer("Список устарел, повтори /watch", show_alert=True)
            return
        item_id = candidates[idx]
        await state.update_data(item_id=item_id)
        await _safe_edit(
            callback,
            f"Предмет: <code>{html.escape(item_id)}</code>\nВыбери город:",
            reply_markup=build_watch_cities_keyboard(),
        )
        await callback.answer()

    @router.callback_query(WatchCB.filter(F.step == "loc"))
    async def on_watch_loc(callback: CallbackQuery, callback_data: WatchCB, state: FSMContext) -> None:
        data = await state.get_data()
        if not data.get("item_id"):
            await callback.answer("Сессия /watch устарела, повтори /watch", show_alert=True)
            return
        norm_loc = normalize_location_id(callback_data.val)
        if norm_loc is None:
            await callback.answer("Некорректный город", show_alert=True)
            return
        await state.update_data(location_id=norm_loc)
        await _safe_edit(
            callback,
            f"Город: <b>{html.escape(resolve_city_name(norm_loc))}</b>\nВыбери тип ордера:",
            reply_markup=build_watch_side_keyboard(),
        )
        await callback.answer()

    @router.callback_query(WatchCB.filter(F.step == "side"))
    async def on_watch_side(callback: CallbackQuery, callback_data: WatchCB, state: FSMContext) -> None:
        data = await state.get_data()
        if not data.get("item_id") or not data.get("location_id"):
            await callback.answer("Сессия /watch устарела, повтори /watch", show_alert=True)
            return
        if callback_data.val not in ("request", "offer"):
            await callback.answer("Некорректный тип ордера", show_alert=True)
            return
        await state.update_data(auction_type=callback_data.val)
        side_label = "BUY" if callback_data.val == "request" else "SELL"
        await _safe_edit(
            callback,
            f"Тип: <b>{side_label}</b>\nВыбери качество:",
            reply_markup=build_watch_quality_keyboard(),
        )
        await callback.answer()

    @router.callback_query(WatchCB.filter(F.step == "qual"))
    async def on_watch_qual(callback: CallbackQuery, callback_data: WatchCB, state: FSMContext) -> None:
        data = await state.get_data()
        item_id = str(data.get("item_id", ""))
        loc_id = str(data.get("location_id", ""))
        auction_type = str(data.get("auction_type", ""))
        if not item_id or not loc_id or auction_type not in ("request", "offer"):
            await callback.answer("Сессия /watch устарела, повтори /watch", show_alert=True)
            return
        try:
            quality = int(callback_data.val)
        except ValueError:
            await callback.answer("Некорректное качество", show_alert=True)
            return
        if not (1 <= quality <= 5):
            await callback.answer("Качество должно быть 1..5", show_alert=True)
            return
        await state.update_data(quality=quality)
        hint = ""
        async with session_factory() as session:
            book = await MarketService(MarketRepository(session)).get_orderbook(
                item_id=item_id,
                location_id=loc_id,
                quality=quality,
                limit=5,
            )
        buy_s = format_silver(book.best_buy) if book.best_buy is not None else "—"
        sell_s = format_silver(book.best_sell) if book.best_sell is not None else "—"
        hint = f"\nСейчас в БД: Buy <code>{buy_s}</code> / Sell <code>{sell_s}</code>"
        q_name = QUALITY_NAMES.get(quality, str(quality))
        side_s = "BUY" if auction_type == "request" else "SELL"
        sent_ok = await _safe_edit(
            callback,
            f"<b>{html.escape(resolve_city_name(loc_id))} · {side_s}</b> <code>{html.escape(item_id)}</code>\n"
            f"Введи свою цену (качество <b>{html.escape(q_name)}</b>, целое число, /cancel для отмены):{hint}",
        )
        if not sent_ok:
            await callback.answer("Сессия устарела, повтори /watch", show_alert=True)
            return
        await state.set_state(WatchState.waiting_price)
        await callback.answer()

    @router.message(WatchState.waiting_price, ~F.text.startswith("/"))
    async def on_watch_price(message: Message, state: FSMContext) -> None:
        my_price = parse_silver_input(message.text or "")
        if my_price is None:
            await message.answer("Введи целое число от 1 до 9 223 372 036 854 775 807 или /cancel.")
            return

        data = await state.get_data()
        await clear_input_state(state)
        item_id = str(data.get("item_id", ""))
        loc_id = str(data.get("location_id", ""))
        auction_type = str(data.get("auction_type", "request"))
        quality = int(data.get("quality", 1))
        if not item_id or not loc_id or auction_type not in ("request", "offer") or not (1 <= quality <= 5):
            await message.answer("Сессия /watch истекла. Запусти команду заново.")
            return

        beaten_by: int | None = None
        async with session_factory() as session:
            repo = TrackingRepository(session)
            service = TrackedOrderService(repo, event_bus)
            try:
                created = await service.create_order(
                    TrackedOrderCreate(
                        item_id=item_id,
                        location_id=loc_id,
                        quality=quality,
                        auction_type=auction_type,
                        my_price=my_price,
                    )
                )
            except (AppException, PydanticValidationError) as exc:
                await message.answer(f"Ошибка: {exc}")
                return
            own_ids = list(await repo.list_all_own_order_ids(recent_done_hours=settings.ORDER_TTL_HOURS))
            await session.commit()
            top_rows, count, _ = await MarketRepository(session).get_competing_orders(
                item_id=created.item_id,
                location_id=created.location_id,
                auction_type=created.auction_type,
                tracked_quality=created.quality,
                my_price=created.my_price,
                exclude_order_ids=own_ids,
                now=datetime.now(UTC),
                limit=1,
                freshness_minutes=settings.COMPETITOR_FRESHNESS_MINUTES,
            )
            if count > 0 and top_rows:
                beaten_by = int(top_rows[0].unit_price)

        await service.notify_changed("tg_watch_created")
        side_s = "BUY" if created.auction_type == "request" else "SELL"
        q_name = QUALITY_NAMES.get(created.quality, str(created.quality))
        warn_text = (
            f"\n⚠️ Внимание: в БД уже есть свежий конкурент по <code>{format_silver(beaten_by)}</code>!"
            if beaten_by is not None
            else ""
        )
        await message.answer(
            f"✅ Добавлен <b>{side_s}</b> <code>{html.escape(created.item_id)}</code> ({html.escape(q_name)}) "
            f"в <b>{html.escape(resolve_city_name(created.location_id))}</b> "
            f"по <code>{format_silver(created.my_price)}</code>.{warn_text}",
            parse_mode="HTML",
        )

    return router
