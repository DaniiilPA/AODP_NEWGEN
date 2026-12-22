"""Compact ``CallbackData`` definitions (<= 64 bytes per Telegram API limit)."""

from aiogram.filters.callback_data import CallbackData


class AlertActionCB(CallbackData, prefix="al"):
    """Inline button actions under outbid alert cards (no mute buttons)."""

    action: str  # "r1" (reprice +-1) | "rc" (custom price) | "ig" (ignore) | "dn" (done)
    tid: str  # tracked_order_id.hex (32 chars)
    price: int = 0


class OrdersNavCB(CallbackData, prefix="on"):
    """Navigation callback for ``/orders`` menus and pagination."""

    view: str  # "menu" | "outbid" | "city"
    loc: str = ""
    page: int = 0


class OrderItemCB(CallbackData, prefix="oi"):
    """Actions on an individual tracked order inside ``/orders``."""

    action: str  # "view" | "ig" | "unig" | "igi" (ignore item) | "dn"
    tid: str


class WatchCB(CallbackData, prefix="wt"):
    """Selection steps inside the manual ``/watch`` fallback command."""

    step: str  # "item" | "loc" | "side" | "qual"
    val: str


class IgnoredCB(CallbackData, prefix="ig"):
    """Remove action inside the ``/ignored`` blacklist manager."""

    action: str  # "rm"
    idx: int


class BookCB(CallbackData, prefix="bk"):
    """Item selection callback when ``/book`` matches multiple catalog items."""

    idx: int
