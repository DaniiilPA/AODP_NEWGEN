"""Handlers for inline buttons under outbid alert cards (no mute buttons)."""

from __future__ import annotations

import logging
import uuid
from typing import Any

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.exceptions import AppException
from app.core.tg_formatting import format_silver
from app.infra.nats_bus import EventBus
from app.repositories.tracking_repo import TrackingRepository
from app.schemas.tracking import TrackedOrderUpdate
from app.services.order_watcher_service import TrackedOrderService
from app.workers.tg.callbacks import AlertActionCB

logger = logging.getLogger(__name__)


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

    async def _apply_update(
        tracked_id: uuid.UUID,
        payload: TrackedOrderUpdate,
        reason: str,
    ) -> str:
        async with session_factory() as session:
            service = TrackedOrderService(TrackingRepository(session), event_bus)
            updated, resolved = await service.update_order(tracked_id, payload)
            await session.commit()
        await service.notify_changed(reason)
        if resolved is not None:
            await service.notify_resolved([resolved])
        return updated.status

    @router.callback_query(AlertActionCB.filter(F.action == "r1"))
    async def on_reprice_plus_one(callback: CallbackQuery, callback_data: AlertActionCB) -> None:
        if callback_data.price <= 0:
            await callback.answer("Некорректная цена", show_alert=True)
            return
        try:
            tracked_id = uuid.UUID(hex=callback_data.tid)
            await _apply_update(tracked_id, TrackedOrderUpdate(my_price=callback_data.price), "tg_reprice")
        except (ValueError, AppException) as exc:
            await callback.answer(str(exc)[:180], show_alert=True)
            return
        await callback.answer(f"✅ Переставлен на {format_silver(callback_data.price)}")

    @router.callback_query(AlertActionCB.filter(F.action == "rc"))
    async def on_reprice_custom(callback: CallbackQuery, callback_data: AlertActionCB, state: FSMContext) -> None:
        await state.set_state(RepriceState.waiting_price)
        await state.update_data(tracked_id=callback_data.tid)
        if isinstance(callback.message, Message):
            await callback.message.answer(
                "✏️ Введи новую цену (целое число, например <code>2466</code>):", parse_mode="HTML"
            )
        await callback.answer()

    @router.message(RepriceState.waiting_price, F.text.casefold().in_(("/cancel", "отмена")))
    async def on_reprice_cancel(message: Message, state: FSMContext) -> None:
        await state.clear()
        await message.answer("Отменено.")

    @router.message(RepriceState.waiting_price, ~F.text.startswith("/"))
    async def on_reprice_custom_input(message: Message, state: FSMContext) -> None:
        raw = (message.text or "").replace(" ", "").replace("_", "").strip()
        try:
            new_price = int(raw)
        except ValueError:
            await message.answer("Введи положительное целое число или /cancel.")
            return
        if new_price <= 0 or new_price > 9_223_372_036_854_775_807:
            await message.answer("Цена должна быть от 1 до 9 223 372 036 854 775 807. Попробуй снова или /cancel.")
            return

        data: dict[str, Any] = await state.get_data()
        tid_hex = str(data.get("tracked_id", ""))
        await state.clear()
        try:
            tracked_id = uuid.UUID(hex=tid_hex)
            await _apply_update(tracked_id, TrackedOrderUpdate(my_price=new_price), "tg_reprice_custom")
        except (ValueError, AppException) as exc:
            await message.answer(f"Ошибка: {exc}")
            return
        await message.answer(f"✅ Обновил цену на <code>{format_silver(new_price)}</code>.", parse_mode="HTML")

    @router.callback_query(AlertActionCB.filter(F.action == "ig"))
    async def on_ignore_order(callback: CallbackQuery, callback_data: AlertActionCB) -> None:
        try:
            tracked_id = uuid.UUID(hex=callback_data.tid)
            await _apply_update(tracked_id, TrackedOrderUpdate(status="ignored"), "tg_ignore")
        except (ValueError, AppException) as exc:
            await callback.answer(str(exc)[:180], show_alert=True)
            return
        await callback.answer("🚫 Выкинут из отслежки")

    @router.callback_query(AlertActionCB.filter(F.action == "dn"))
    async def on_done_order(callback: CallbackQuery, callback_data: AlertActionCB) -> None:
        try:
            tracked_id = uuid.UUID(hex=callback_data.tid)
            await _apply_update(tracked_id, TrackedOrderUpdate(status="done"), "tg_done")
        except (ValueError, AppException) as exc:
            await callback.answer(str(exc)[:180], show_alert=True)
            return
        await callback.answer("🗑 Ордер завершён")

    return router
