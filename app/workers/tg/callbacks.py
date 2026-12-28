"""Compact ``CallbackData`` definitions (<= 64 bytes per Telegram API limit)."""

from aiogram.filters.callback_data import CallbackData


class AlertActionCB(CallbackData, prefix="al"):
    """Inline button actions under outbid alert cards (no mute buttons)."""

    action: str  # "r1" (reprice +-1) | "rc" (custom price) | "ak" (dismiss) | "ig" (ignore) | "dn" (done)
    tid: str  # tracked_order_id.hex (32 chars)
    price: int = 0


class OrdersNavCB(CallbackData, prefix="on"):
    """Navigation callback for ``/orders`` menus and pagination."""

    view: str  # "menu" | "outbid" | "all" | "city"
    loc: str = ""
    page: int = 0


class OrderItemCB(CallbackData, prefix="oi"):
    """Actions on an individual tracked order inside ``/orders``."""

    action: str  # "view" | "ig" | "unig" | "igi" (ignore all cities) | "igc" (ignore city) | "dn"
    tid: str


class WatchCB(CallbackData, prefix="wt"):
    """Selection steps inside the manual ``/watch`` fallback command."""

    step: str  # "item" | "loc" | "side" | "qual"
    val: str


class IgnoredCB(CallbackData, prefix="ig"):
    """Remove and pagination actions inside the ``/ignored`` blacklist manager."""

    action: str  # "rm" | "pg"
    idx: int = 0
    page: int = 0
    key: str = ""


class BookCB(CallbackData, prefix="bk"):
    """Item selection callback when ``/book`` matches multiple catalog items."""

    idx: int


class EnchCB(CallbackData, prefix="en"):
    """Item selection callback when ``/ench`` matches multiple enchantable items."""

    idx: int
