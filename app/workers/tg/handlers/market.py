"""Handlers for ``/start``, ``/help``, ``/status``, ``/book``, ``/pause``, and ``/resume``."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from aiogram import Router
from aiogram.filters import Command
from aiogram.types import Message
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.tg_formatting import (
    ROYAL_CITIES,
    FormattedBookRow,
    FormattedHeartbeat,
    format_orderbook_card,
    format_status_card,
    resolve_item_label,
)
from app.repositories.catalog_repo import CatalogRepository
from app.repositories.market_repo import MarketRepository
from app.repositories.tracking_repo import TrackingRepository
from app.services.market_service import MarketService

HELP_TEXT = (
    "<b>Albion Market Bot</b>\n\n"
    "Команды:\n"
    "• /orders — управление ордерами (перебитые + 5 городов)\n"
    "• /status — состояние NATS, БД и клиентов <code>-i</code>\n"
    "• /book &lt;предмет&gt; — быстрый стакан по городам\n"
    "• /watch &lt;предмет&gt; — вручную добавить ордер\n"
    "• /pause — тихий режим (только для твоего чата)\n"
    "• /resume — включить уведомления обратно"
)


def build_market_router(*, session_factory: async_sessionmaker[AsyncSession]) -> Router:
    """Create router handling utility, market snapshot, and personal pause commands."""
    router = Router(name="market")

    @router.message(Command("start", "help"))
    async def cmd_help(message: Message) -> None:
        await message.answer(HELP_TEXT, parse_mode="HTML")

    @router.message(Command("pause"))
    async def cmd_pause(message: Message) -> None:
        now = datetime.now(UTC)
        async with session_factory() as session:
            await TrackingRepository(session).set_chat_paused(chat_id=message.chat.id, is_paused=True, now=now)
            await session.commit()
        await message.answer("🔕 Уведомления для этого чата поставлены на паузу. Напиши /resume чтобы вернуть.")

    @router.message(Command("resume"))
    async def cmd_resume(message: Message) -> None:
        now = datetime.now(UTC)
        async with session_factory() as session:
            await TrackingRepository(session).set_chat_paused(chat_id=message.chat.id, is_paused=False, now=now)
            await session.commit()
        await message.answer("🔔 Уведомления для этого чата снова включены.")

    @router.message(Command("status"))
    async def cmd_status(message: Message) -> None:
        now = datetime.now(UTC)
        async with session_factory() as session:
            market_repo = MarketRepository(session)
            tracking_repo = TrackingRepository(session)
            stats = await market_repo.get_stats(now=now)
            orders_5m = await market_repo.count_recent_orders(since=now - timedelta(minutes=5))
            orders_60m = await market_repo.count_recent_orders(since=now - timedelta(minutes=60))
            tracked_counts = await tracking_repo.count_by_status()
            hb_rows = await tracking_repo.list_heartbeats()
            is_paused = await tracking_repo.is_chat_paused(message.chat.id)

        heartbeats = [
            FormattedHeartbeat(
                client_label=h.client_label,
                last_endpoint=h.last_endpoint,
                last_seen_at=h.last_seen_at,
                total_requests=h.total_requests,
            )
            for h in hb_rows
        ]
        text = format_status_card(
            active_orders=stats.active_orders,
            total_orders=stats.total_orders,
            orders_5m=orders_5m,
            orders_60m=orders_60m,
            latest_order_updated_at=stats.latest_order_updated_at,
            latest_gold_price=stats.latest_gold_price,
            tracked_counts=tracked_counts,
            heartbeats=heartbeats,
            is_paused=is_paused,
            now=now,
        )
        await message.answer(text, parse_mode="HTML")

    @router.message(Command("book"))
    async def cmd_book(message: Message) -> None:
        parts = (message.text or "").split(maxsplit=1)
        if len(parts) < 2 or not parts[1].strip():
            await message.answer(
                "Использование: <code>/book T5_RELIC</code> или <code>/book душа</code>", parse_mode="HTML"
            )
            return
        query = parts[1].strip()
        async with session_factory() as session:
            items = await CatalogRepository(session).search_items(query, limit=1)
            if items:
                item_id = items[0].unique_name
                item_label = resolve_item_label(item_id, items[0].name_ru, items[0].name_en)
            else:
                item_id = query.upper()
                item_label = item_id

            market_service = MarketService(MarketRepository(session))
            rows: list[FormattedBookRow] = []
            for loc_id, city_name in ROYAL_CITIES:
                book = await market_service.get_orderbook(item_id=item_id, location_id=loc_id, quality=1, limit=5)
                rows.append(
                    FormattedBookRow(
                        location_name=city_name,
                        best_buy=book.best_buy,
                        best_sell=book.best_sell,
                        spread=book.spread,
                        updated_at=None,
                    )
                )
        await message.answer(format_orderbook_card(item_label=item_label, rows=rows), parse_mode="HTML")

    return router
