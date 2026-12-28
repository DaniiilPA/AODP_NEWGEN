"""Pure Telegram HTML message formatting helpers.

This module lives in ``app/core/`` and performs zero ``aiogram``, DB, or network I/O.
All dynamic text is escaped with ``html.escape`` and messages are clamped below
Telegram's 4096-character limit.
"""

from __future__ import annotations

import html
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from html.parser import HTMLParser

from app.core.catalog_parser import parse_item_metadata

MAX_TG_MESSAGE_LEN = 4000
_MAX_PG_INT64 = 9_223_372_036_854_775_807
_SILVER_STRIP_RE = re.compile(r"[\s_,]+")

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
    updated_at: datetime | None = None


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
    alert_dismissed: bool = False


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


def parse_silver_input(raw: str | None) -> int | None:
    """Parse user-entered positive integer silver supporting spaces/underscores/commas (e.g. ``135 000``)."""
    if not raw:
        return None
    cleaned = _SILVER_STRIP_RE.sub("", raw.strip())
    if not cleaned or len(cleaned) > 19 or not cleaned.isascii() or not cleaned.isdigit():
        return None
    val = int(cleaned)
    if val <= 0 or val > _MAX_PG_INT64:
        return None
    return val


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


def format_item_tag(item_id: str) -> str:
    """Return compact tier/enchant prefix such as ``T6.3``, ``T5``, or ``@2``."""
    tier, enchant, _ = parse_item_metadata(item_id)
    if tier is not None and enchant > 0:
        return f"T{tier}.{enchant}"
    if tier is not None:
        return f"T{tier}"
    if enchant > 0:
        return f"@{enchant}"
    return ""


def format_item_button_label(
    item_id: str,
    name_ru: str | None = None,
    name_en: str | None = None,
    *,
    max_len: int = 40,
) -> str:
    """Format a compact button label keeping tier/enchant visible at the front."""
    display = (name_ru or "").strip() or (name_en or "").strip() or item_id
    tag = format_item_tag(item_id)
    label = f"{tag} {display}" if tag and display != item_id else display
    if len(label) > max_len:
        return label[: max(1, max_len - 1)].rstrip() + "…"
    return label


_ALLOWED_HTML_TAGS = frozenset({"b", "i", "code", "u", "s", "a", "pre"})


class _OpenTagTracker(HTMLParser):
    """Track unclosed Telegram HTML tags in truncated markup."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self.stack: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        lower = tag.lower()
        if lower in _ALLOWED_HTML_TAGS:
            self.stack.append(lower)

    def handle_endtag(self, tag: str) -> None:
        lower = tag.lower()
        if lower in self.stack:
            for idx in range(len(self.stack) - 1, -1, -1):
                if self.stack[idx] == lower:
                    del self.stack[idx:]
                    break


def _closing_tags_for(fragment: str) -> str:
    tracker = _OpenTagTracker()
    tracker.feed(fragment)
    tracker.close()
    return "".join(f"</{tag}>" for tag in reversed(tracker.stack))


def _trim_incomplete_markup(fragment: str) -> str:
    """Drop any truncated HTML tag or HTML entity at the end of ``fragment``."""
    last_lt = fragment.rfind("<")
    last_gt = fragment.rfind(">")
    if last_lt > last_gt:
        fragment = fragment[:last_lt]
    last_amp = fragment.rfind("&")
    last_semi = fragment.rfind(";")
    if last_amp > last_semi and len(fragment) - last_amp <= 10:
        fragment = fragment[:last_amp]
    return fragment.rstrip()


def clamp_message(text: str, *, max_len: int = MAX_TG_MESSAGE_LEN) -> str:
    """Ensure rendered HTML stays valid and safely under Telegram's 4096-character limit."""
    if len(text) <= max_len:
        return text
    suffix = "\n<i>…(обрезано)</i>"
    budget = max(0, max_len - len(suffix))
    truncated = text[:budget]

    # Prefer cutting cleanly at a newline boundary when we keep at least half the budget.
    last_nl = truncated.rfind("\n")
    if last_nl >= budget // 2:
        truncated = truncated[:last_nl]

    truncated = _trim_incomplete_markup(truncated)
    closing = _closing_tags_for(truncated)
    while closing and len(truncated) + len(closing) + len(suffix) > max_len:
        overflow = len(truncated) + len(closing) + len(suffix) - max_len
        truncated = _trim_incomplete_markup(truncated[: max(0, len(truncated) - overflow - 1)])
        closing = _closing_tags_for(truncated)
    return f"{truncated}{closing}{suffix}"


def _fmt_age(ts: datetime | None, now: datetime) -> str:
    if ts is None:
        return "—"
    secs = max(0, int((now - ts).total_seconds()))
    if secs < 60:
        return f"{secs}с назад"
    if secs < 3600:
        return f"{secs // 60}м назад"
    return f"{secs // 3600}ч назад"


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
    now: datetime | None = None,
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
        q_tag = f" [Q{comp.quality}]" if comp.quality != quality else ""
        age_tag = ""
        if now is not None and comp.updated_at is not None and (now - comp.updated_at).total_seconds() >= 120:
            age_tag = f" ({_fmt_age(comp.updated_at, now)})"
        lines.append(
            f"• <code>{format_silver(comp.unit_price)}</code> ({diff_sign}{format_silver(comp.diff)}) "
            f"— {format_silver(comp.amount)} шт.{q_tag}{age_tag}"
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
    if reason == "competitor_gone":
        return "✅ Конкурент исчез — ты снова топ-1"
    if reason == "dismissed":
        return "👌 Скрыто до нового перебития"
    return "✅ Закрыто"


def _status_icon(status: str, *, alert_dismissed: bool = False) -> str:
    if status == "outbid" and alert_dismissed:
        return "🟠"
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
        q_part = f" [Q{order.quality}]" if order.quality > 1 else ""
        comp_part = ""
        if order.status == "outbid" and order.last_notified_price is not None:
            comp_part = f" → <code>{format_silver(order.last_notified_price)}</code> (×{max(order.outbid_count, 1)})"
        lines.append(
            f"{_status_icon(order.status, alert_dismissed=order.alert_dismissed)} <b>{side}</b> {html.escape(order.item_label)}{q_part}{char_part}\n"
            f"   Цена: <code>{format_silver(order.my_price)}</code>{comp_part}"
        )

    if total_pages > 1:
        lines.append(f"\n<i>Стр. {page + 1} / {total_pages}</i>")
    return clamp_message("\n".join(lines))


def format_order_detail(order: FormattedTrackedOrder) -> str:
    """Render a single tracked order detail view."""
    side = "BUY" if order.auction_type == "request" else "SELL"
    q_label = QUALITY_NAMES.get(order.quality, str(order.quality))
    status_suffix = " (алерт скрыт)" if (order.status == "outbid" and order.alert_dismissed) else ""
    lines = [
        f"{_status_icon(order.status, alert_dismissed=order.alert_dismissed)} <b>{html.escape(order.location_name)} · {side}</b>",
        f"Предмет: <code>{html.escape(order.item_label)}</code>",
        f"Качество: {html.escape(q_label)} · Статус: <b>{html.escape(order.status)}</b>{status_suffix}",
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


def _compact_item_name(item_label: str, item_id: str | None = None) -> str:
    """Strip redundant trailing ``(ITEM_ID)`` and prepend tier/enchant tag when absent."""
    short_name = item_label
    if item_id:
        id_suffix = f" ({item_id})"
        if short_name.endswith(id_suffix):
            short_name = short_name[: -len(id_suffix)].strip()
        tag = format_item_tag(item_id)
        if tag and not short_name.startswith(tag) and short_name != item_id:
            short_name = f"{tag} {short_name}"
    return short_name


def format_orders_menu(
    *,
    active_count: int,
    outbid_count: int,
    ignored_count: int,
    active_orders: Sequence[FormattedTrackedOrder],
    total_active_orders: int | None = None,
) -> str:
    """Render ``/orders`` menu header together with a compact city-grouped active orders overview."""
    lines = [
        "<b>📦 Управление ордерами</b>",
        f"🟢 Active: {active_count} · 🔴 Outbid: {outbid_count} · 🚫 Ignored: {ignored_count}",
    ]
    if not active_orders:
        lines.append("\nАктивных ордеров нет.")
    else:
        last_city: str | None = None
        for order in active_orders:
            if order.location_name != last_city:
                lines.append(f"\n<b>📍 {html.escape(order.location_name)}</b>")
                last_city = order.location_name
            side = "BUY" if order.auction_type == "request" else "SELL"
            compact_name = _compact_item_name(order.item_label, order.item_id)
            q_part = f" [Q{order.quality}]" if order.quality > 1 else ""
            char_part = f" [{html.escape(order.character_name)}]" if order.character_name else ""
            comp_part = ""
            if order.status == "outbid" and order.last_notified_price is not None:
                comp_part = (
                    f" → <code>{format_silver(order.last_notified_price)}</code> (×{max(order.outbid_count, 1)})"
                )
            lines.append(
                f"{_status_icon(order.status, alert_dismissed=order.alert_dismissed)} <b>{side}</b> {html.escape(compact_name)}{q_part}{char_part} "
                f"— <code>{format_silver(order.my_price)}</code>{comp_part}"
            )
        total = total_active_orders if total_active_orders is not None else len(active_orders)
        if total > len(active_orders):
            lines.append(f"\n<i>…и ещё {total - len(active_orders)} (нажми «Все активные» или выбери город)</i>")
    lines.append("\nВыбери город или список для управления:")
    return clamp_message("\n".join(lines))


def format_order_button_label(
    *,
    status: str,
    auction_type: str,
    item_label: str,
    my_price: int,
    item_id: str | None = None,
    max_len: int = 40,
    alert_dismissed: bool = False,
) -> str:
    """Build a compact button label keeping status icon, side, tier/enchant, and full price visible."""
    icon = _status_icon(status, alert_dismissed=alert_dismissed)
    side = "BUY" if auction_type == "request" else "SELL"
    prefix = f"{icon} {side} "
    suffix = f" ({format_silver(my_price)})"
    name_budget = max_len - len(prefix) - len(suffix)
    if name_budget <= 1:
        return f"{prefix}{suffix.lstrip()}"[:max_len]
    short_name = _compact_item_name(item_label, item_id)
    if len(short_name) > name_budget:
        short_name = short_name[: name_budget - 1].rstrip() + "…"
    return f"{prefix}{short_name}{suffix}"


def format_orderbook_card(
    *,
    item_label: str,
    rows: Sequence[FormattedBookRow],
    now: datetime | None = None,
) -> str:
    """Render a cross-city best buy/sell summary for ``/book``."""
    lines = [f"📖 <b>Стакан: {html.escape(item_label)}</b>", ""]
    for row in rows:
        buy = f"<code>{format_silver(row.best_buy)}</code>" if row.best_buy is not None else "—"
        sell = f"<code>{format_silver(row.best_sell)}</code>" if row.best_sell is not None else "—"
        spread = f" (спред {format_silver(row.spread)})" if row.spread is not None else ""
        age = f" · {_fmt_age(row.updated_at, now)}" if now is not None and row.updated_at is not None else ""
        lines.append(f"• <b>{html.escape(row.location_name)}</b>: Buy {buy} / Sell {sell}{spread}{age}")
    return clamp_message("\n".join(lines))


def format_ignored_list(items: Sequence[tuple[str, str, str]]) -> str:
    """Render ``/ignored`` blacklist summary from ``(item_label, location_name, item_id)`` rows."""
    lines = ["<b>🚫 Чёрный список предметов (/ignored)</b>"]
    if not items:
        lines.append("\nЧёрный список пуст.")
        return "\n".join(lines)
    lines.append("")
    for item_label, location_name, _item_id in items:
        scope = location_name if location_name else "Все города"
        lines.append(f"• <code>{html.escape(item_label)}</code> — {html.escape(scope)}")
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
    orders_5m_by_source: dict[str, int] | None = None,
    orders_60m_by_source: dict[str, int] | None = None,
    nats_connected: bool | None = None,
) -> str:
    """Render system health and client heartbeat summary for ``/status``."""
    pause_label = "🔕 НА ПАУЗЕ (только этот чат)" if is_paused else "🔔 Активны"
    lines = [
        "<b>⚙️ Статус Albion Market Platform</b>",
        f"Уведомления: {pause_label}",
    ]
    if nats_connected is not None:
        nats_label = "🟢 Подключён" if nats_connected else "🔴 Отключён"
        lines.append(f"Локальный NATS: {nats_label}")
    lines.extend(
        [
            "",
            "<b>Рынок (PostgreSQL):</b>",
            f"• Активных ордеров: <code>{format_silver(active_orders)}</code> (всего {format_silver(total_orders)})",
            f"• Обновлено за 5м / 60м: <code>{format_silver(orders_5m)}</code> / <code>{format_silver(orders_60m)}</code>",
        ]
    )
    if orders_5m_by_source is not None and orders_60m_by_source is not None:
        nats_5m = orders_5m_by_source.get("aodp_nats", 0)
        nats_60m = orders_60m_by_source.get("aodp_nats", 0)
        cli_5m = orders_5m_by_source.get("my_client", 0)
        cli_60m = orders_60m_by_source.get("my_client", 0)
        lines.append(
            f"  └ AODP NATS: {format_silver(nats_5m)}/{format_silver(nats_60m)} · "
            f"Мой клиент: {format_silver(cli_5m)}/{format_silver(cli_60m)}"
        )
    lines.extend(
        [
            f"• Последний ордер: {_fmt_age(latest_order_updated_at, now)}",
            f"• Золото: <code>{format_silver(latest_gold_price)}</code>" if latest_gold_price else "• Золото: —",
            "",
            "<b>Отслеживаемые ордера:</b>",
            f"• 🟢 Active: {tracked_counts.get('active', 0)} · 🔴 Outbid: {tracked_counts.get('outbid', 0)} "
            f"· 🚫 Ignored: {tracked_counts.get('ignored', 0)}",
            "",
            "<b>Клиенты (-i):</b>",
        ]
    )
    if not heartbeats:
        lines.append("• Пока нет запросов")
    else:
        for hb in heartbeats:
            lines.append(
                f"• <b>{html.escape(hb.client_label)}</b>: {_fmt_age(hb.last_seen_at, now)} "
                f"(<code>{html.escape(hb.last_endpoint)}</code>, {format_silver(hb.total_requests)} запр.)"
            )
    return clamp_message("\n".join(lines))


@dataclass(frozen=True, slots=True)
class FormattedSauceRow:
    """Compact sauce comparison row for Telegram ``/food``."""

    level: int
    craft_cost: int | None
    buy_cost: int | None
    recommended_method: str


@dataclass(frozen=True, slots=True)
class FormattedFoodRow:
    """Compact dish profitability row for Telegram ``/food``."""

    label: str
    item_id: str
    unit_cost: int | None
    best_sell_price: int | None
    best_sell_city: str | None
    profit_per_batch: int | None
    roi_pct: str | None
    silver_per_focus: str | None
    amount_crafted: int = 10


@dataclass(frozen=True, slots=True)
class FormattedEnchantStep:
    """Compact enchant transition row for Telegram ``/ench``."""

    from_enchant: int
    to_enchant: int
    materials_cost: int | None
    total_cost: int | None
    target_market_price: int | None
    savings_vs_buying_target: int | None
    profit_vs_market: int | None


def _format_decimal_silver(raw: str) -> str:
    """Format a decimal silver string like ``'1250.50'`` as ``'1 250.50'`` (or ``'1 250'`` for ``.00``)."""
    cleaned = raw.strip()
    if "." in cleaned:
        int_part, frac_part = cleaned.split(".", 1)
        if int_part.isascii() and int_part.isdigit():
            fmt_int = format_silver(int(int_part))
            return fmt_int if set(frac_part) <= {"0"} else f"{fmt_int}.{frac_part}"
    elif cleaned.isascii() and cleaned.isdigit():
        return format_silver(int(cleaned))
    return cleaned


def format_food_card(
    *,
    query: str | None,
    rrr_pct: str,
    chosen_fillet_price: str | None,
    sauces: Sequence[FormattedSauceRow],
    dishes: Sequence[FormattedFoodRow],
    total_recipes: int | None = None,
) -> str:
    """Render compact Fish Sauces + Cooking profitability card for Telegram ``/food``."""
    header = f"🍲 <b>Еда и Соусы: {html.escape(query)}</b>" if query else "🍲 <b>Еда и Рыбные соусы</b>"
    fillet_str = (
        f"<code>{html.escape(_format_decimal_silver(chosen_fillet_price))}</code>" if chosen_fillet_price else "—"
    )
    lines = [header, f"RRR: <b>{html.escape(rrr_pct)}%</b> · 1 филе: {fillet_str}", "", "<b>Соусы (RRR 0%):</b>"]
    for s in sauces:
        craft_s = f"<code>{format_silver(s.craft_cost)}</code>" if s.craft_cost is not None else "—"
        buy_s = f"<code>{format_silver(s.buy_cost)}</code>" if s.buy_cost is not None else "—"
        tag = "крафт" if s.recommended_method == "craft" else ("купить" if s.recommended_method == "buy" else "нет цен")
        lines.append(f"• Соус .{s.level}: крафт {craft_s} / buy {buy_s} → <b>{tag}</b>")

    lines.append("")
    lines.append("<b>Блюда:</b>")
    if not dishes:
        if total_recipes is not None and total_recipes > 0:
            lines.append("• По запросу ничего не найдено.")
        else:
            lines.append("• Рецепты не найдены (запусти <code>sync_catalog --recipes-only</code>).")
    else:
        for d in dishes:
            name = html.escape(_compact_item_name(d.label, d.item_id))
            batch_s = f" (×{d.amount_crafted})"
            cost_s = format_silver(d.unit_cost) if d.unit_cost is not None else "—"
            sell_s = format_silver(d.best_sell_price) if d.best_sell_price is not None else "—"
            city_s = f" ({html.escape(d.best_sell_city)})" if d.best_sell_city else ""
            if d.profit_per_batch is not None:
                sign = "+" if d.profit_per_batch > 0 else ""
                roi_s = f" {d.roi_pct}%" if d.roi_pct else ""
                foc_s = f" · {d.silver_per_focus}/фок" if d.silver_per_focus else ""
                prof_s = f"профит батча <b>{sign}{format_silver(d.profit_per_batch)}</b>{roi_s}{foc_s}"
            else:
                prof_s = "нет цен"
            lines.append(
                f"• <b>{name}</b>{batch_s}: себест. <code>{cost_s}</code> · sell <code>{sell_s}</code>{city_s} → {prof_s}"
            )
    return clamp_message("\n".join(lines))


def format_enchant_card(
    *,
    title: str,
    tier: int,
    artifact_count: int,
    rune_price: int | None,
    soul_price: int | None,
    relic_price: int | None,
    steps: Sequence[FormattedEnchantStep],
) -> str:
    """Render compact enchanting calculator card for Telegram ``/ench``."""
    r_s = f"<code>{format_silver(rune_price)}</code>" if rune_price is not None else "—"
    s_s = f"<code>{format_silver(soul_price)}</code>" if soul_price is not None else "—"
    re_s = f"<code>{format_silver(relic_price)}</code>" if relic_price is not None else "—"
    lines = [
        f"✨ <b>Зачарование: {html.escape(title)}</b>",
        f"Тир <b>T{tier}</b> · Слот: <b>{artifact_count}</b> арт.",
        f"Руны: {r_s} · Души: {s_s} · Реликты: {re_s}",
        "",
    ]
    for st in steps:
        mat_s = f"<code>{format_silver(st.materials_cost)}</code>" if st.materials_cost is not None else "—"
        parts = [f"• <b>.{st.from_enchant}→.{st.to_enchant}</b>: мат. {mat_s}"]
        if st.total_cost is not None:
            parts.append(f"итого <code>{format_silver(st.total_cost)}</code>")
        if st.target_market_price is not None:
            parts.append(f"рынок <code>{format_silver(st.target_market_price)}</code>")
        if st.savings_vs_buying_target is not None:
            sign = "+" if st.savings_vs_buying_target > 0 else ""
            parts.append(f"выгода <b>{sign}{format_silver(st.savings_vs_buying_target)}</b>")
        if st.profit_vs_market is not None:
            p_sign = "+" if st.profit_vs_market > 0 else ""
            parts.append(f"профит <b>{p_sign}{format_silver(st.profit_vs_market)}</b>")
        lines.append(" · ".join(parts))
    return clamp_message("\n".join(lines))
