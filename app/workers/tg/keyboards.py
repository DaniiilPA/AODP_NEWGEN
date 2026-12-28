"""Inline keyboard builders for outbid alert cards, ``/orders``, and ``/watch``."""

from __future__ import annotations

import uuid
from collections.abc import Sequence

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from app.core.tg_formatting import EXTRA_CITIES, QUALITY_NAMES, ROYAL_CITIES, format_silver
from app.workers.tg.callbacks import AlertActionCB, BookCB, EnchCB, IgnoredCB, OrderItemCB, OrdersNavCB, WatchCB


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
                    text="👌 Скрыть до нового перебития",
                    callback_data=AlertActionCB(action="ak", tid=tid_hex, price=0).pack(),
                )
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
    active_total_count: int | None = None,
    city_counts: dict[str, int] | None = None,
    extra_locations: Sequence[tuple[str, str]] = (),
) -> InlineKeyboardMarkup:
    """Build top-level ``/orders`` menu with Outbid/All buttons, 5 Royal Cities, and extra locations."""
    top_row = [
        InlineKeyboardButton(
            text=f"🔴 Перебитые ({outbid_count})",
            callback_data=OrdersNavCB(view="outbid", loc="", page=0).pack(),
        )
    ]
    if active_total_count is not None:
        top_row.append(
            InlineKeyboardButton(
                text=f"📋 Все активные ({active_total_count})",
                callback_data=OrdersNavCB(view="all", loc="", page=0).pack(),
            )
        )
    rows: list[list[InlineKeyboardButton]] = [top_row]

    def _city_label(loc_id: str, name: str) -> str:
        if city_counts is not None:
            cnt = city_counts.get(loc_id, 0)
            if cnt > 0:
                return f"{name} ({cnt})"
        return name

    city_buttons = [
        InlineKeyboardButton(
            text=_city_label(loc_id, name),
            callback_data=OrdersNavCB(view="city", loc=loc_id, page=0).pack(),
        )
        for loc_id, name in ROYAL_CITIES
    ]
    for loc_id, name in extra_locations:
        try:
            cb_data = OrdersNavCB(view="city", loc=loc_id, page=0).pack()
        except ValueError:
            continue
        city_buttons.append(
            InlineKeyboardButton(
                text=_city_label(loc_id, name),
                callback_data=cb_data,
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


def build_order_detail_keyboard(
    *,
    tracked_id: uuid.UUID,
    status: str,
    back_view: str = "menu",
    back_loc: str = "",
    back_page: int = 0,
) -> InlineKeyboardMarkup:
    """Build management buttons appropriate for a single tracked order's current status."""
    tid_hex = tracked_id.hex
    try:
        back_cb = OrdersNavCB(view=back_view, loc=back_loc, page=back_page).pack()
    except ValueError:
        back_cb = OrdersNavCB(view="menu", loc="", page=0).pack()
    back_row = [InlineKeyboardButton(text="⬅️ К списку", callback_data=back_cb)]
    if status == "done":
        return InlineKeyboardMarkup(inline_keyboard=[back_row])

    if status == "ignored":
        return InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text="▶️ Вернуть в отслежку",
                        callback_data=OrderItemCB(action="unig", tid=tid_hex).pack(),
                    ),
                    InlineKeyboardButton(
                        text="🗑 Завершить",
                        callback_data=OrderItemCB(action="dn", tid=tid_hex).pack(),
                    ),
                ],
                [
                    InlineKeyboardButton(
                        text="🚫 Игнорить в городе",
                        callback_data=OrderItemCB(action="igc", tid=tid_hex).pack(),
                    ),
                    InlineKeyboardButton(
                        text="🚫 Игнорить везде",
                        callback_data=OrderItemCB(action="igi", tid=tid_hex).pack(),
                    ),
                ],
                back_row,
            ]
        )

    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="✏️ Изменить цену",
                    callback_data=AlertActionCB(action="rc", tid=tid_hex, price=0).pack(),
                ),
                InlineKeyboardButton(
                    text="❌ Не отслеживать",
                    callback_data=OrderItemCB(action="ig", tid=tid_hex).pack(),
                ),
            ],
            [
                InlineKeyboardButton(
                    text="🚫 Игнорить в городе",
                    callback_data=OrderItemCB(action="igc", tid=tid_hex).pack(),
                ),
                InlineKeyboardButton(
                    text="🚫 Игнорить везде",
                    callback_data=OrderItemCB(action="igi", tid=tid_hex).pack(),
                ),
            ],
            [
                InlineKeyboardButton(
                    text="🗑 Завершить",
                    callback_data=OrderItemCB(action="dn", tid=tid_hex).pack(),
                ),
            ],
            back_row,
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


def build_watch_quality_keyboard() -> InlineKeyboardMarkup:
    """Build quality selector (Q1-Q5) for ``/watch``."""
    buttons = [
        InlineKeyboardButton(text=f"Q{q} {name}", callback_data=WatchCB(step="qual", val=str(q)).pack())
        for q, name in QUALITY_NAMES.items()
    ]
    rows = [buttons[:1], buttons[1:3], buttons[3:5]]
    return InlineKeyboardMarkup(inline_keyboard=rows)


def build_ignored_keyboard(
    items: Sequence[tuple[int, str]] | Sequence[tuple[int, str, str]],
    *,
    page: int = 0,
    total_pages: int = 1,
) -> InlineKeyboardMarkup:
    """Build paginated remove buttons for the ``/ignored`` blacklist manager."""
    rows: list[list[InlineKeyboardButton]] = []
    for entry in items:
        if len(entry) == 3:
            idx, label, item_key = entry
        else:
            idx, label = entry
            item_key = ""
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"❌ {label[:38]}",
                    callback_data=IgnoredCB(action="rm", idx=idx, page=page, key=item_key).pack(),
                )
            ]
        )
    if total_pages > 1:
        nav_row: list[InlineKeyboardButton] = []
        if page > 0:
            nav_row.append(
                InlineKeyboardButton(text="⬅️", callback_data=IgnoredCB(action="pg", idx=0, page=page - 1).pack())
            )
        nav_row.append(
            InlineKeyboardButton(
                text=f"{page + 1}/{total_pages}", callback_data=IgnoredCB(action="pg", idx=0, page=page).pack()
            )
        )
        if page + 1 < total_pages:
            nav_row.append(
                InlineKeyboardButton(text="➡️", callback_data=IgnoredCB(action="pg", idx=0, page=page + 1).pack())
            )
        rows.append(nav_row)
    return InlineKeyboardMarkup(inline_keyboard=rows)


def build_book_items_keyboard(items: Sequence[tuple[int, str]]) -> InlineKeyboardMarkup:
    """Build item selection buttons when ``/book`` matches multiple items."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=label[:40],
                    callback_data=BookCB(idx=idx).pack(),
                )
            ]
            for idx, label in items
        ]
    )


def build_ench_items_keyboard(items: Sequence[tuple[int, str]]) -> InlineKeyboardMarkup:
    """Build item selection buttons when ``/ench`` matches multiple enchantable items."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text=label[:40],
                    callback_data=EnchCB(idx=idx).pack(),
                )
            ]
            for idx, label in items
        ]
    )
