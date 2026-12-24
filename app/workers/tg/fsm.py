"""Targeted FSM cleanup and user input parsing helpers preserving inline pickers."""

from __future__ import annotations

import re

from aiogram.fsm.context import FSMContext

_MAX_PG_INT64 = 9_223_372_036_854_775_807
_SEPARATORS_RE = re.compile(r"[\s_,]+")

_TRANSIENT_INPUT_KEYS = (
    "tracked_id",
    "original_price",
    "watch_candidates",
    "item_id",
    "location_id",
    "auction_type",
    "quality",
)


def parse_silver_input(raw: str) -> int | None:
    """Parse a positive silver price ignoring spaces, NBSP, underscores, and commas."""
    cleaned = _SEPARATORS_RE.sub("", raw or "")
    if not cleaned:
        return None
    try:
        value = int(cleaned)
    except ValueError:
        return None
    if value <= 0 or value > _MAX_PG_INT64:
        return None
    return value


async def clear_input_state(state: FSMContext) -> None:
    """Exit any active FSM input state without wiping ``/book`` or ``/ignored`` pickers."""
    await state.set_state(None)
    data = await state.get_data()
    if any(key in data for key in _TRANSIENT_INPUT_KEYS):
        cleaned = {k: v for k, v in data.items() if k not in _TRANSIENT_INPUT_KEYS}
        await state.set_data(cleaned)
