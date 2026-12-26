"""Handlers for inline buttons under outbid alert cards (no mute buttons)."""

from __future__ import annotations

import html
import logging
import uuid
from datetime import UTC, datetime
from typing import Any

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import settings
from app.core.exceptions import AppException
from app.core.tg_formatting import format_silver, resolve_city_name, resolve_item_label
from app.infra.nats_bus import EventBus
from app.repositories.catalog_repo import CatalogRepository
from app.repositories.market_repo import MarketRepository
from app.repositories.tracking_repo import TrackingRepository
from app.schemas.tracking import TrackedOrderUpdate
from app.services.order_watcher_service import TrackedOrderService
from app.workers.tg.callbacks import AlertActionCB
from app.workers.tg.fsm import clear_input_state, parse_silver_input

logger = logging.getLogger(__name__)
_MAX_PG_INT64 = 9_223_372_036_854_775_807


class RepriceState(StatesGroup):
    """FSM waiting for the user to type a custom price."""

    waiting_price = State()


def build_alerts_router(
    *,
    session_factory: async_sessionmaker[AsyncSession],
    event_bus: EventBus,
) -> Router:
    """Create router handling inline button clicks under outbid alert cards."""
    router = Router(name="alerts")

    async def _check_fresh_competitor_warning(
        *,
        session: AsyncSession,
        item_id: str,
        location_id: str,
        auction_type: str,
        quality: int,
        my_price: int,
        exclude_order_ids: list[int],
    ) -> int | None:
        top_rows, count, _ = await MarketRepository(session).get_competing_orders(
            item_id=item_id,
            location_id=location_id,
            auction_type=auction_type,
            tracked_quality=quality,
            my_price=my_price,
            exclude_order_ids=exclude_order_ids,
            now=datetime.now(UTC),
            limit=1,
            freshness_minutes=settings.COMPETITOR_FRESHNESS_MINUTES,
        )
        if count > 0 and top_rows:
            return int(top_rows[0].unit_price)
        return None

    @router.callback_query(AlertActionCB.filter(F.action == "r1"))
    async def on_reprice_plus_one(callback: CallbackQuery, callback_data: AlertActionCB, state: FSMContext) -> None:
        await clear_input_state(state)
        if callback_data.price <= 0 or callback_data.price > _MAX_PG_INT64:
            await callback.answer("Некорректная цена", show_alert=True)
            return
        try:
            tracked_id = uuid.UUID(hex=callback_data.tid)
        except ValueError:
            await callback.answer("Некорректный ID", show_alert=True)
            return

        beaten_by: int | None = None
        async with session_factory() as session:
            repo = TrackingRepository(session)
            row = await repo.get_by_id_for_update(tracked_id)
            if row is None or row.status != "outbid":
                await callback.answer("Ордер уже обновлён или закрыт тиммейтом", show_alert=True)
                return
            improves = (
                callback_data.price > row.my_price
                if row.auction_type == "request"
                else callback_data.price < row.my_price
            )
            if not improves:
                await callback.answer("Цена уже лучше или обновлена тиммейтом", show_alert=True)
                return
            service = TrackedOrderService(repo, event_bus)
            try:
                updated, resolved = await service.update_order(
                    tracked_id,
                    TrackedOrderUpdate(my_price=callback_data.price),
                )
            except AppException as exc:
                await callback.answer(str(exc)[:180], show_alert=True)
                return
            own_ids = list(await repo.list_all_own_order_ids(recent_done_hours=settings.ORDER_TTL_HOURS))
            await session.commit()
            beaten_by = await _check_fresh_competitor_warning(
                session=session,
                item_id=updated.item_id,
                location_id=updated.location_id,
                auction_type=updated.auction_type,
                quality=updated.quality,
                my_price=updated.my_price,
                exclude_order_ids=own_ids,
            )

        if resolved is not None:
            await service.notify_resolved([resolved])
        await service.notify_changed("tg_reprice")

        if beaten_by is not None:
            await callback.answer(
                f"✅ Переставлен на {format_silver(callback_data.price)}, ⚠️ но уже перебито до {format_silver(beaten_by)}!",
                show_alert=True,
            )
        else:
            await callback.answer(f"✅ Переставлен на {format_silver(callback_data.price)}")

    @router.callback_query(AlertActionCB.filter(F.action == "rc"))
    async def on_reprice_custom(callback: CallbackQuery, callback_data: AlertActionCB, state: FSMContext) -> None:
        try:
            tracked_id = uuid.UUID(hex=callback_data.tid)
        except ValueError:
            await callback.answer("Некорректный ID", show_alert=True)
            return

        async with session_factory() as session:
            row = await TrackingRepository(session).get_by_id(tracked_id)
            if row is None or row.status in ("done", "ignored"):
                await callback.answer("Ордер уже закрыт или игнорируется", show_alert=True)
                return
            catalog = CatalogRepository(session)
            item = await catalog.get_item_by_unique_name(row.item_id)
            loc = await catalog.get_location_by_id(row.location_id)
            item_label = resolve_item_label(row.item_id, item.name_ru if item else None, item.name_en if item else None)
            city_name = resolve_city_name(row.location_id, loc.name if loc else None)
            side = "BUY" if row.auction_type == "request" else "SELL"
            current_price = row.my_price

        prompt_text = (
            f"✏️ Введи новую цену для <b>{html.escape(city_name)} · {side}</b> "
            f"<code>{html.escape(item_label)}</code>\n"
            f"Текущая цена: <code>{format_silver(current_price)}</code> (/cancel для отмены):"
        )
        if isinstance(callback.message, Message):
            await callback.message.answer(prompt_text, parse_mode="HTML")
        elif callback.message is not None and callback.bot is not None:
            await callback.bot.send_message(callback.message.chat.id, prompt_text, parse_mode="HTML")
        else:
            await callback.answer("Не удалось открыть ввод цены. Используй /orders.", show_alert=True)
            return
        await state.set_state(RepriceState.waiting_price)
        await state.update_data(tracked_id=callback_data.tid, original_price=current_price)
        await callback.answer()

    @router.message(
        RepriceState.waiting_price,
        ~F.text.startswith("/"),
        F.text.casefold() != "отмена",
    )
    async def on_reprice_custom_input(message: Message, state: FSMContext) -> None:
        new_price = parse_silver_input(message.text or "")
        if new_price is None:
            await message.answer("Введи положительное целое число (до 9 223 372 036 854 775 807) или /cancel.")
            return

        data: dict[str, Any] = await state.get_data()
        tid_hex = str(data.get("tracked_id", ""))
        original_price = data.get("original_price")
        await clear_input_state(state)
        try:
            tracked_id = uuid.UUID(hex=tid_hex)
        except ValueError:
            await message.answer("Ошибка: некорректный ID ордера.")
            return

        beaten_by: int | None = None
        async with session_factory() as session:
            repo = TrackingRepository(session)
            row = await repo.get_by_id_for_update(tracked_id)
            if row is None or row.status in ("done", "ignored"):
                await message.answer("Ордер уже закрыт или игнорируется тиммейтом.")
                return
            if isinstance(original_price, int) and row.my_price != original_price:
                await message.answer(
                    f"⚠️ Тиммейт уже изменил цену с <code>{format_silver(original_price)}</code> на "
                    f"<code>{format_silver(row.my_price)}</code>.\n"
                    "Нажми «Своя цена» ещё раз, если всё равно хочешь поменять.",
                    parse_mode="HTML",
                )
                return
            if new_price == row.my_price:
                await message.answer("Цена совпадает с текущей — ордер не изменён.")
                return
            service = TrackedOrderService(repo, event_bus)
            try:
                updated, resolved = await service.update_order(tracked_id, TrackedOrderUpdate(my_price=new_price))
            except AppException as exc:
                await message.answer(f"Ошибка: {exc}")
                return
            own_ids = list(await repo.list_all_own_order_ids(recent_done_hours=settings.ORDER_TTL_HOURS))
            await session.commit()
            beaten_by = await _check_fresh_competitor_warning(
                session=session,
                item_id=updated.item_id,
                location_id=updated.location_id,
                auction_type=updated.auction_type,
                quality=updated.quality,
                my_price=updated.my_price,
                exclude_order_ids=own_ids,
            )

        if resolved is not None:
            await service.notify_resolved([resolved])
        await service.notify_changed("tg_reprice_custom")

        if beaten_by is not None:
            await message.answer(
                f"✅ Обновил цену на <code>{format_silver(new_price)}</code>.\n"
                f"⚠️ Внимание: в БД уже есть свежий конкурент по <code>{format_silver(beaten_by)}</code>!",
                parse_mode="HTML",
            )
        else:
            await message.answer(f"✅ Обновил цену на <code>{format_silver(new_price)}</code>.", parse_mode="HTML")

    @router.callback_query(AlertActionCB.filter(F.action == "ak"))
    async def on_dismiss_alert(callback: CallbackQuery, callback_data: AlertActionCB, state: FSMContext) -> None:
        await clear_input_state(state)
        try:
            tracked_id = uuid.UUID(hex=callback_data.tid)
        except ValueError:
            await callback.answer("Некорректный ID", show_alert=True)
            return
        async with session_factory() as session:
            repo = TrackingRepository(session)
            row = await repo.get_by_id_for_update(tracked_id)
            if row is None or row.status != "outbid":
                await callback.answer("Ордер уже обновлён или закрыт", show_alert=True)
                return
            if row.alert_dismissed:
                await callback.answer("Карточка уже скрыта", show_alert=True)
                return
            service = TrackedOrderService(repo, event_bus, market_repo=MarketRepository(session))
            try:
                resolved = await service.dismiss_outbid_alert(tracked_id)
            except AppException as exc:
                await callback.answer(str(exc)[:180], show_alert=True)
                return
            await session.commit()
        await service.notify_resolved([resolved])
        await service.notify_changed("tg_dismiss")
        await callback.answer("👌 Скрыто до нового перебития")

    @router.callback_query(AlertActionCB.filter(F.action == "ig"))
    async def on_ignore_order(callback: CallbackQuery, callback_data: AlertActionCB, state: FSMContext) -> None:
        await clear_input_state(state)
        try:
            tracked_id = uuid.UUID(hex=callback_data.tid)
        except ValueError:
            await callback.answer("Некорректный ID", show_alert=True)
            return
        async with session_factory() as session:
            repo = TrackingRepository(session)
            row = await repo.get_by_id_for_update(tracked_id)
            if row is None or row.status in ("done", "ignored"):
                await callback.answer("Ордер уже закрыт или игнорируется", show_alert=True)
                return
            service = TrackedOrderService(repo, event_bus)
            try:
                _, resolved = await service.update_order(tracked_id, TrackedOrderUpdate(status="ignored"))
            except AppException as exc:
                await callback.answer(str(exc)[:180], show_alert=True)
                return
            await session.commit()
        if resolved is not None:
            await service.notify_resolved([resolved])
        await service.notify_changed("tg_ignore")
        await callback.answer("🚫 Выкинут из отслежки")

    @router.callback_query(AlertActionCB.filter(F.action == "dn"))
    async def on_done_order(callback: CallbackQuery, callback_data: AlertActionCB, state: FSMContext) -> None:
        await clear_input_state(state)
        try:
            tracked_id = uuid.UUID(hex=callback_data.tid)
        except ValueError:
            await callback.answer("Некорректный ID", show_alert=True)
            return
        async with session_factory() as session:
            repo = TrackingRepository(session)
            row = await repo.get_by_id_for_update(tracked_id)
            if row is None or row.status == "done":
                await callback.answer("Ордер уже завершён", show_alert=True)
                return
            service = TrackedOrderService(repo, event_bus)
            try:
                _, resolved = await service.update_order(tracked_id, TrackedOrderUpdate(status="done"))
            except AppException as exc:
                await callback.answer(str(exc)[:180], show_alert=True)
                return
            await session.commit()
        if resolved is not None:
            await service.notify_resolved([resolved])
        await service.notify_changed("tg_done")
        await callback.answer("🗑 Ордер завершён")

    return router
