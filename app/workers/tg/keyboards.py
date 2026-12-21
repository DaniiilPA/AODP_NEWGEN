"""Inline keyboard builders for outbid alert cards, ``/orders``, and ``/watch``."""

from __future__ import annotations

import uuid
from collections.abc import Sequence

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from app.core.tg_formatting import EXTRA_CITIES, ROYAL_CITIES, format_silver
from app.workers.tg.callbacks import AlertActionCB, OrderItemCB, OrdersNavCB, WatchCB


def build_outbid_keyboard(
    *,
    tracked_id: uuid.UUID,
    auction_type: str,
    suggested_reprice: int,
) -> InlineKeyboardMarkup:
    """Build inline buttons under an outbid alert card (intentionally NO mute buttons)."""
    tid_hex = tracked_id.hex
    step_label = "+1" if auction_type == "request" else "-1"
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=f"✅ Переставил {step_label} ({format_silver(suggested_reprice)})",
                    callback_data=AlertActionCB(action="r1", tid=tid_hex, price=suggested_reprice).pack(),
                ),
                InlineKeyboardButton(
                    text="✏️ Своя цена",
                    callback_data=AlertActionCB(action="rc", tid=tid_hex, price=0).pack(),
                ),
            ],
            [
                InlineKeyboardButton(
                    text="❌ Не отслеживать",
                    callback_data=AlertActionCB(action="ig", tid=tid_hex, price=0).pack(),
                ),
                InlineKeyboardButton(
                    text="🗑 Завершить",
                    callback_data=AlertActionCB(action="dn", tid=tid_hex, price=0).pack(),
                ),
            ],
        ]
    )


def build_orders_menu_keyboard(
    *,
    outbid_count: int,
    extra_location_ids: set[str],
) -> InlineKeyboardMarkup:
    """Build top-level ``/orders`` menu with Outbid button and 5 Royal Cities."""
    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(
                text=f"🔴 Перебитые ({outbid_count})",
                callback_data=OrdersNavCB(view="outbid", loc="", page=0).pack(),
            )
        ]
    ]
    city_buttons = [
        InlineKeyboardButton(
            text=name,
            callback_data=OrdersNavCB(view="city", loc=loc_id, page=0).pack(),
        )
        for loc_id, name in ROYAL_CITIES
    ]
    for loc_id, name in EXTRA_CITIES:
        if loc_id in extra_location_ids:
            city_buttons.append(
                InlineKeyboardButton(
                    text=name,
                    callback_data=OrdersNavCB(view="city", loc=loc_id, page=0).pack(),
                )
            )
    for i in range(0, len(city_buttons), 2):
        rows.append(city_buttons[i : i + 2])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def build_orders_list_keyboard(
    *,
    items: Sequence[tuple[uuid.UUID, str]],
    view: str,
    loc: str,
    page: int,
    total_pages: int,
) -> InlineKeyboardMarkup:
    """Build paginated order picker buttons plus navigation controls."""
    rows: list[list[InlineKeyboardButton]] = [
        [
            InlineKeyboardButton(
                text=label[:40],
                callback_data=OrderItemCB(action="view", tid=tid.hex).pack(),
            )
        ]
        for tid, label in items
    ]
    nav_row: list[InlineKeyboardButton] = []
    if page > 0:
        nav_row.append(
            InlineKeyboardButton(
                text="⬅️",
                callback_data=OrdersNavCB(view=view, loc=loc, page=page - 1).pack(),
            )
        )
    nav_row.append(
        InlineKeyboardButton(
            text="🏠 Города",
            callback_data=OrdersNavCB(view="menu", loc="", page=0).pack(),
        )
    )
    if page + 1 < total_pages:
        nav_row.append(
            InlineKeyboardButton(
                text="➡️",
                callback_data=OrdersNavCB(view=view, loc=loc, page=page + 1).pack(),
            )
        )
    rows.append(nav_row)
    return InlineKeyboardMarkup(inline_keyboard=rows)


def build_order_detail_keyboard(*, tracked_id: uuid.UUID, status: str) -> InlineKeyboardMarkup:
    """Build management buttons for a single tracked order."""
    tid_hex = tracked_id.hex
    toggle_btn = (
        InlineKeyboardButton(
            text="▶️ Вернуть в отслежку",
            callback_data=OrderItemCB(action="unig", tid=tid_hex).pack(),
        )
        if status == "ignored"
        else InlineKeyboardButton(
            text="❌ Не отслеживать",
            callback_data=OrderItemCB(action="ig", tid=tid_hex).pack(),
        )
    )
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [toggle_btn],
            [
                InlineKeyboardButton(
                    text="🚫 Игнорить предмет",
                    callback_data=OrderItemCB(action="igi", tid=tid_hex).pack(),
                ),
                InlineKeyboardButton(
                    text="🗑 Завершить",
                    callback_data=OrderItemCB(action="dn", tid=tid_hex).pack(),
                ),
            ],
            [
                InlineKeyboardButton(
                    text="⬅️ К списку",
                    callback_data=OrdersNavCB(view="menu", loc="", page=0).pack(),
                )
            ],
        ]
    )


def build_watch_items_keyboard(items: Sequence[tuple[str, str]]) -> InlineKeyboardMarkup:
    """Build item selection buttons for ``/watch``."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=label[:40],
                    callback_data=WatchCB(step="item", val=item_id[:48]).pack(),
                )
            ]
            for item_id, label in items
        ]
    )


def build_watch_cities_keyboard() -> InlineKeyboardMarkup:
    """Build city selection buttons for ``/watch``."""
    buttons = [
        InlineKeyboardButton(text=name, callback_data=WatchCB(step="loc", val=loc_id).pack())
        for loc_id, name in (*ROYAL_CITIES, *EXTRA_CITIES)
    ]
    rows = [buttons[i : i + 2] for i in range(0, len(buttons), 2)]
    return InlineKeyboardMarkup(inline_keyboard=rows)


def build_watch_side_keyboard() -> InlineKeyboardMarkup:
    """Build Buy/Sell side selector for ``/watch``."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="BUY (request)", callback_data=WatchCB(step="side", val="request").pack()),
                InlineKeyboardButton(text="SELL (offer)", callback_data=WatchCB(step="side", val="offer").pack()),
            ]
        ]
    )
