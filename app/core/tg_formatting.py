"""Pure Telegram HTML message formatting helpers.

This module lives in ``app/core/`` and performs zero ``aiogram``, DB, or network I/O.
All dynamic text is escaped with ``html.escape`` and messages are clamped below
Telegram's 4096-character limit.
"""

from __future__ import annotations

import html
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime

MAX_TG_MESSAGE_LEN = 4000

ROYAL_CITIES: tuple[tuple[str, str], ...] = (
    ("3008", "Martlock"),
    ("2004", "Bridgewatch"),
    ("1002", "Lymhurst"),
    ("4002", "Fort Sterling"),
    ("0007", "Thetford"),
)

EXTRA_CITIES: tuple[tuple[str, str], ...] = (
    ("3005", "Caerleon"),
    ("3003", "Black Market"),
    ("5003", "Brecilien"),
)

CITY_NAMES: dict[str, str] = {loc_id: name for loc_id, name in (*ROYAL_CITIES, *EXTRA_CITIES)}

QUALITY_NAMES: dict[int, str] = {
    1: "Normal",
    2: "Good",
    3: "Outstanding",
    4: "Excellent",
    5: "Masterpiece",
}


@dataclass(frozen=True, slots=True)
class FormattedCompetitor:
    """Pure representation of one competing order line."""

    unit_price: int
    amount: int
    diff: int
    quality: int


@dataclass(frozen=True, slots=True)
class FormattedTrackedOrder:
    """Pure summary row used by ``/orders`` formatting."""

    item_id: str
    item_label: str
    location_name: str
    auction_type: str
    quality: int
    my_price: int
    my_amount: int | None
    character_name: str | None
    status: str
    outbid_count: int
    last_notified_price: int | None


@dataclass(frozen=True, slots=True)
class FormattedHeartbeat:
    """Pure ingest client heartbeat summary used by ``/status``."""

    client_label: str
    last_endpoint: str
    last_seen_at: datetime
    total_requests: int


@dataclass(frozen=True, slots=True)
class FormattedBookRow:
    """Pure per-city orderbook snapshot line used by ``/book``."""

    location_name: str
    best_buy: int | None
    best_sell: int | None
    spread: int | None
    updated_at: datetime | None


def format_silver(amount: int) -> str:
    """Format an integer silver amount with space thousands separators."""
    return f"{amount:,}".replace(",", " ")


def resolve_city_name(location_id: str, catalog_name: str | None = None) -> str:
    """Return human-readable city name for ``location_id``."""
    if location_id in CITY_NAMES:
        return CITY_NAMES[location_id]
    if catalog_name and catalog_name.strip():
        return catalog_name.strip()
    return location_id


def resolve_item_label(item_id: str, name_ru: str | None = None, name_en: str | None = None) -> str:
    """Return localized item label combining RU/EN name with internal ``item_id``."""
    if name_ru and name_ru.strip():
        return f"{name_ru.strip()} ({item_id})"
    if name_en and name_en.strip():
        return f"{name_en.strip()} ({item_id})"
    return item_id


def clamp_message(text: str, *, max_len: int = MAX_TG_MESSAGE_LEN) -> str:
    """Ensure rendered HTML stays safely under Telegram's 4096-character limit."""
    if len(text) <= max_len:
        return text
    suffix = "\n<i>…(обрезано)</i>"
    cutoff = max(0, max_len - len(suffix))
    truncated = text[:cutoff]
    # Avoid cutting inside an incomplete HTML tag or entity.
    last_lt = truncated.rfind("<")
    last_gt = truncated.rfind(">")
    if last_lt > last_gt:
        truncated = truncated[:last_lt]
    return f"{truncated.rstrip()}{suffix}"


def _fmt_source(source: str) -> str:
    return "Мой клиент" if source == "my_client" else "AODP NATS"


def format_outbid_card(
    *,
    item_id: str,
    item_label: str,
    location_name: str,
    auction_type: str,
    quality: int,
    character_name: str | None,
    my_price: int,
    outbid_count: int,
    total_competitors_count: int,
    total_competitors_amount: int,
    competitors: Sequence[FormattedCompetitor],
    source: str,
) -> str:
    """Render an HTML Telegram alert card for an initial or repeat outbid."""
    side_label = "BUY" if auction_type == "request" else "SELL"
    diff_sign = "+" if auction_type == "request" else "-"
    q_label = QUALITY_NAMES.get(quality, str(quality))

    header = f"🔴 <b>{html.escape(location_name)} · {side_label}</b> — <code>{html.escape(item_label)}</code>"
    lines = [header]

    meta_parts: list[str] = [f"Качество: {html.escape(q_label)}"]
    if character_name:
        meta_parts.insert(0, f"👤 Акк: <b>{html.escape(character_name)}</b>")
    if outbid_count > 1:
        meta_parts.append(f"Перебито уже <b>{outbid_count}</b> раз")
    lines.append(" · ".join(meta_parts))
    lines.append(f"💰 Твоя цена: <code>{format_silver(my_price)}</code>")
    lines.append("")

    count_header = (
        f"<b>Ордера выше тебя ({total_competitors_count} шт. · {format_silver(total_competitors_amount)} ед.):</b>"
        if auction_type == "request"
        else f"<b>Ордера ниже тебя ({total_competitors_count} шт. · {format_silver(total_competitors_amount)} ед.):</b>"
    )
    lines.append(count_header)

    for comp in competitors[:5]:
        lines.append(
            f"• <code>{format_silver(comp.unit_price)}</code> ({diff_sign}{format_silver(comp.diff)}) "
            f"— {format_silver(comp.amount)} шт."
        )
    remaining = total_competitors_count - min(len(competitors), 5)
    if remaining > 0:
        lines.append(f"<i>…и ещё {remaining} ордеров</i>")

    lines.append("")
    lines.append(f"📡 Источник: {html.escape(_fmt_source(source))}")
    return clamp_message("\n".join(lines))


def format_resolved_fallback(*, reason: str, new_price: int | None = None) -> str:
    """Fallback text when Telegram refuses message deletion (e.g., >48h old)."""
    if reason == "repriced" and new_price is not None:
        return f"✅ Переставлен на <code>{format_silver(new_price)}</code>"
    if reason == "ignored":
        return "🚫 Выкинут из отслежки"
    if reason == "deleted":
        return "🗑 Удалён"
    return "✅ Закрыто"


def _status_icon(status: str) -> str:
    return {
        "active": "🟢",
        "outbid": "🔴",
        "ignored": "🚫",
        "paused": "⏸",
        "done": "✅",
    }.get(status, "⚪")


def format_orders_page(
    *,
    title: str,
    orders: Sequence[FormattedTrackedOrder],
    page: int,
    total_pages: int,
    group_by_city: bool = False,
) -> str:
    """Render a paginated ``/orders`` view for a city or all outbid orders."""
    lines = [f"<b>{html.escape(title)}</b>"]
    if not orders:
        lines.append("\nНет ордеров.")
        return "\n".join(lines)

    last_city: str | None = None
    for order in orders:
        if group_by_city and order.location_name != last_city:
            lines.append(f"\n<b>📍 {html.escape(order.location_name)}</b>")
            last_city = order.location_name
        side = "BUY" if order.auction_type == "request" else "SELL"
        char_part = f" [{html.escape(order.character_name)}]" if order.character_name else ""
        comp_part = ""
        if order.status == "outbid" and order.last_notified_price is not None:
            comp_part = f" → <code>{format_silver(order.last_notified_price)}</code> (×{max(order.outbid_count, 1)})"
        lines.append(
            f"{_status_icon(order.status)} <b>{side}</b> {html.escape(order.item_label)}{char_part}\n"
            f"   Цена: <code>{format_silver(order.my_price)}</code>{comp_part}"
        )

    if total_pages > 1:
        lines.append(f"\n<i>Стр. {page + 1} / {total_pages}</i>")
    return clamp_message("\n".join(lines))


def format_order_detail(order: FormattedTrackedOrder) -> str:
    """Render a single tracked order detail view."""
    side = "BUY" if order.auction_type == "request" else "SELL"
    q_label = QUALITY_NAMES.get(order.quality, str(order.quality))
    lines = [
        f"{_status_icon(order.status)} <b>{html.escape(order.location_name)} · {side}</b>",
        f"Предмет: <code>{html.escape(order.item_label)}</code>",
        f"Качество: {html.escape(q_label)} · Статус: <b>{html.escape(order.status)}</b>",
        f"Твоя цена: <code>{format_silver(order.my_price)}</code>",
    ]
    if order.my_amount is not None:
        lines.append(f"Количество: {format_silver(order.my_amount)} шт.")
    if order.character_name:
        lines.append(f"Аккаунт: <b>{html.escape(order.character_name)}</b>")
    if order.status == "outbid" and order.last_notified_price is not None:
        lines.append(
            f"Перебито (×{max(order.outbid_count, 1)}): топ <code>{format_silver(order.last_notified_price)}</code>"
        )
    return clamp_message("\n".join(lines))


def format_orderbook_card(*, item_label: str, rows: Sequence[FormattedBookRow]) -> str:
    """Render a cross-city best buy/sell summary for ``/book``."""
    lines = [f"📖 <b>Стакан: {html.escape(item_label)}</b>", ""]
    for row in rows:
        buy = f"<code>{format_silver(row.best_buy)}</code>" if row.best_buy is not None else "—"
        sell = f"<code>{format_silver(row.best_sell)}</code>" if row.best_sell is not None else "—"
        spread = f" (спред {format_silver(row.spread)})" if row.spread is not None else ""
        lines.append(f"• <b>{html.escape(row.location_name)}</b>: Buy {buy} / Sell {sell}{spread}")
    return clamp_message("\n".join(lines))


def format_status_card(
    *,
    active_orders: int,
    total_orders: int,
    orders_5m: int,
    orders_60m: int,
    latest_order_updated_at: datetime | None,
    latest_gold_price: int | None,
    tracked_counts: dict[str, int],
    heartbeats: Sequence[FormattedHeartbeat],
    is_paused: bool,
    now: datetime,
) -> str:
    """Render system health and client heartbeat summary for ``/status``."""

    def _age(ts: datetime | None) -> str:
        if ts is None:
            return "—"
        secs = max(0, int((now - ts).total_seconds()))
        if secs < 60:
            return f"{secs}с назад"
        if secs < 3600:
            return f"{secs // 60}м назад"
        return f"{secs // 3600}ч назад"

    pause_label = "🔕 НА ПАУЗЕ (только этот чат)" if is_paused else "🔔 Активны"
    lines = [
        "<b>⚙️ Статус Albion Market Platform</b>",
        f"Уведомления: {pause_label}",
        "",
        "<b>Рынок (PostgreSQL):</b>",
        f"• Активных ордеров: <code>{format_silver(active_orders)}</code> (всего {format_silver(total_orders)})",
        f"• Обновлено за 5м / 60м: <code>{format_silver(orders_5m)}</code> / <code>{format_silver(orders_60m)}</code>",
        f"• Последний ордер: {_age(latest_order_updated_at)}",
        f"• Золото: <code>{format_silver(latest_gold_price)}</code>" if latest_gold_price else "• Золото: —",
        "",
        "<b>Отслеживаемые ордера:</b>",
        f"• 🟢 Active: {tracked_counts.get('active', 0)} · 🔴 Outbid: {tracked_counts.get('outbid', 0)} "
        f"· 🚫 Ignored: {tracked_counts.get('ignored', 0)}",
        "",
        "<b>Клиенты (-i):</b>",
    ]
    if not heartbeats:
        lines.append("• Пока нет запросов")
    else:
        for hb in heartbeats:
            lines.append(
                f"• <b>{html.escape(hb.client_label)}</b>: {_age(hb.last_seen_at)} "
                f"(<code>{html.escape(hb.last_endpoint)}</code>, {format_silver(hb.total_requests)} запр.)"
            )
    return clamp_message("\n".join(lines))
