"""Targeted FSM cleanup and user input parsing helpers preserving inline pickers."""

from __future__ import annotations

from aiogram.fsm.context import FSMContext

from app.core.tg_formatting import parse_silver_input

__all__ = ["_TRANSIENT_INPUT_KEYS", "clear_input_state", "parse_silver_input"]

_TRANSIENT_INPUT_KEYS = (
    "tracked_id",
    "original_price",
    "watch_candidates",
    "item_id",
    "location_id",
    "auction_type",
    "quality",
)


async def clear_input_state(state: FSMContext) -> None:
    """Exit any active FSM input state without wiping ``/book``, ``/ench``, or ``/ignored`` pickers."""
    await state.set_state(None)
    data = await state.get_data()
    if any(key in data for key in _TRANSIENT_INPUT_KEYS):
        cleaned = {k: v for k, v in data.items() if k not in _TRANSIENT_INPUT_KEYS}
        await state.set_data(cleaned)
