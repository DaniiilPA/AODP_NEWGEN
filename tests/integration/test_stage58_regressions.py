"""Stage 5.8 regression tests for dismissing outbid alert cards until a new competitor arrives."""

from __future__ import annotations

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from aiogram.methods import AnswerCallbackQuery, DeleteMessage, EditMessageText, SendMessage
from aiogram.types import CallbackQuery, Chat, Message, Update, User
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.normalization import NormalizedMarketOrder
from app.db.models.tracking import TrackedOrder, TrackedOrderAlert, TrackedOrderCompetitor
from app.repositories.market_repo import MarketRepository
from app.repositories.tracking_repo import TrackingRepository
from app.schemas.events import (
    SUBJECT_ALERT_OUTBID,
    SUBJECT_TRACKED_RESOLVED,
    OrderUpsertedEvent,
)
from app.schemas.tracking import TrackedOrderCreate
from app.services.order_watcher_service import OrderWatcherService, TrackedOrderService
from app.workers.tg.callbacks import AlertActionCB
from app.workers.tg.sender import ThrottledTelegramSender
from app.workers.tg_notifier import TgNotifierService, build_dispatcher
from tests.conftest import FakeEventBus

pytestmark = pytest.mark.integration


class _TgStubBot:
    id = 42

    def __init__(self) -> None:
        self._next_id = 400
        self.sent: list[tuple[int, int, str]] = []
        self.edited: list[tuple[int, int, str]] = []
        self.deleted: list[tuple[int, int]] = []
        self.answers: list[tuple[str, bool]] = []

    async def usernames(self) -> tuple[str, ...]:
        return ("MyBot",)

    async def __call__(self, method: Any, request_timeout: int | None = None) -> Any:
        if isinstance(method, SendMessage):
            self._next_id += 1
            self.sent.append((int(method.chat_id), self._next_id, method.text))
            return Message(
                message_id=self._next_id,
                date=datetime.now(UTC),
                chat=Chat(id=int(method.chat_id), type="private"),
                text=method.text,
            )
        if isinstance(method, EditMessageText):
            self.edited.append((int(method.chat_id or 0), int(method.message_id or 0), method.text))
            return True
        if isinstance(method, DeleteMessage):
            self.deleted.append((int(method.chat_id), int(method.message_id)))
            return True
        if isinstance(method, AnswerCallbackQuery):
            self.answers.append((method.text or "", bool(method.show_alert)))
            return True
        raise AssertionError(f"Unexpected Telegram method: {type(method)!r}")

    async def send_message(
        self, chat_id: int, text: str, *, parse_mode: str | None = None, reply_markup: Any = None
    ) -> Any:
        self._next_id += 1
        self.sent.append((chat_id, self._next_id, text))
        return SimpleNamespace(message_id=self._next_id)

    async def edit_message_text(
        self, text: str, *, chat_id: int, message_id: int, parse_mode: str | None = None, reply_markup: Any = None
    ) -> Any:
        self.edited.append((chat_id, message_id, text))
        return True

    async def delete_message(self, *, chat_id: int, message_id: int) -> bool:
        self.deleted.append((chat_id, message_id))
        return True


def _session_factory(db_session: AsyncSession) -> Any:
    @asynccontextmanager
    async def _factory() -> AsyncGenerator[AsyncSession, None]:
        yield db_session

    return _factory


def _cb_update(update_id: int, chat_id: int, data: str, now: datetime) -> Update:
    user = User(id=chat_id, is_bot=False, first_name="Tester")
    chat = Chat(id=chat_id, type="private")
    msg = Message(message_id=update_id, date=now, chat=chat, text="card")
    cb = CallbackQuery(id=f"cb-{update_id}", from_user=user, chat_instance="ci", data=data, message=msg)
    return Update(update_id=update_id, callback_query=cb)


def _msg_update(update_id: int, chat_id: int, text: str, now: datetime) -> Update:
    user = User(id=chat_id, is_bot=False, first_name="Tester")
    chat = Chat(id=chat_id, type="private")
    msg = Message(message_id=update_id, date=now, chat=chat, from_user=user, text=text)
    return Update(update_id=update_id, message=msg)


async def test_dismiss_deletes_cards_suppresses_old_dumper_and_reconcile_then_alerts_on_new_competitor(
    db_session: AsyncSession, fake_event_bus: FakeEventBus
) -> None:
    now = datetime(2026, 12, 26, 14, 0, tzinfo=UTC)
    exp = now + timedelta(days=10)
    tracking = TrackingRepository(db_session)
    market_repo = MarketRepository(db_session)
    watcher = OrderWatcherService(fake_event_bus)
    bot = _TgStubBot()
    notifier = TgNotifierService(
        session_factory=_session_factory(db_session),
        sender=ThrottledTelegramSender(
            bot,  # type: ignore[arg-type]
            min_interval_seconds=0.0,
            per_chat_min_interval_seconds=0.0,
        ),
        allowed_chat_ids=[111, 222],
    )
    await fake_event_bus.subscribe(SUBJECT_ALERT_OUTBID, notifier.handle_outbid_event_bytes)
    await fake_event_bus.subscribe(SUBJECT_TRACKED_RESOLVED, notifier.handle_resolved_event_bytes)

    dp = build_dispatcher(
        session_factory=_session_factory(db_session),
        event_bus=fake_event_bus,
        allowed_chat_ids=[111, 222],
    )

    order = await tracking.create(
        TrackedOrderCreate(
            item_id="T6_SWORD",
            location_id="3008",
            quality=1,
            auction_type="offer",
            my_price=150_000,
            my_amount=2,
            my_order_id=81001,
            character_name="rapiraprime",
        ),
        location_id="3008",
    )
    await watcher.reload_cache(tracking)

    # 1. Dumper C1 at 130_000 triggers outbid alert in both chats.
    await market_repo.upsert_orders(
        [
            NormalizedMarketOrder(
                order_id=81002,
                item_id="T6_SWORD",
                location_id="3008",
                quality=1,
                auction_type="offer",
                unit_price=130_000,
                amount=1,
                expires_at=exp,
                source="my_client",
            )
        ],
        now=now,
    )
    alerts1, upd1 = await watcher.handle_order_upserted(
        OrderUpsertedEvent(
            order_id=81002,
            item_id="T6_SWORD",
            location_id="3008",
            quality=1,
            auction_type="offer",
            unit_price=130_000,
            amount=1,
            source="my_client",
            observed_at=now,
            expires_at=exp,
        ),
        repo=tracking,
        market_repo=market_repo,
        now=now,
    )
    assert len(alerts1) == 1
    watcher.apply_cache_update(upd1)
    await watcher.publish_alerts(alerts1)
    assert len(bot.sent) == 2
    first_msg_ids = sorted(mid for _, mid, _ in bot.sent)

    # 2. User clicks [👌 Скрыть до нового перебития].
    await dp.feed_update(
        bot,  # type: ignore[arg-type]
        _cb_update(10, 111, AlertActionCB(action="ak", tid=order.id.hex, price=0).pack(), now),
    )
    reloaded = await db_session.get(TrackedOrder, order.id)
    assert reloaded is not None
    assert reloaded.status == "outbid"
    assert reloaded.alert_dismissed is True
    assert sorted(mid for _, mid in bot.deleted) == first_msg_ids
    assert (
        await db_session.execute(select(TrackedOrderAlert).where(TrackedOrderAlert.tracked_order_id == order.id))
    ).scalars().all() == []

    # 3. reconcile_alerts() must NOT re-send a dismissed alert.
    closed, sent = await notifier.reconcile_alerts()
    assert closed == 0 and sent == 0

    # 4. Repeat of dumper C1 at 130_000 is suppressed.
    await watcher.reload_cache(tracking)
    repeat_alerts, _ = await watcher.handle_order_upserted(
        OrderUpsertedEvent(
            order_id=81002,
            item_id="T6_SWORD",
            location_id="3008",
            quality=1,
            auction_type="offer",
            unit_price=130_000,
            amount=1,
            source="aodp_nats",
            observed_at=now + timedelta(minutes=1),
            expires_at=exp,
        ),
        repo=tracking,
        market_repo=market_repo,
        now=now + timedelta(minutes=1),
    )
    assert repeat_alerts == []

    # 5. /orders shows the dismissed order with orange icon.
    await dp.feed_update(bot, _msg_update(11, 111, "/orders", now))  # type: ignore[arg-type]
    assert "🟠 <b>SELL</b> T6" in bot.sent[-1][2]

    # 6. New competitor C2 at 145_000 (between 130_000 and 150_000) re-alerts in both chats!
    bot.sent.clear()
    await market_repo.upsert_orders(
        [
            NormalizedMarketOrder(
                order_id=81003,
                item_id="T6_SWORD",
                location_id="3008",
                quality=1,
                auction_type="offer",
                unit_price=145_000,
                amount=1,
                expires_at=exp,
                source="aodp_nats",
            )
        ],
        now=now + timedelta(minutes=2),
    )
    alerts2, upd2 = await watcher.handle_order_upserted(
        OrderUpsertedEvent(
            order_id=81003,
            item_id="T6_SWORD",
            location_id="3008",
            quality=1,
            auction_type="offer",
            unit_price=145_000,
            amount=1,
            source="aodp_nats",
            observed_at=now + timedelta(minutes=2),
            expires_at=exp,
        ),
        repo=tracking,
        market_repo=market_repo,
        now=now + timedelta(minutes=2),
    )
    assert len(alerts2) == 1
    assert alerts2[0].outbid_count == 2
    watcher.apply_cache_update(upd2)
    await watcher.publish_alerts(alerts2)

    reloaded2 = await db_session.get(TrackedOrder, order.id)
    assert reloaded2 is not None
    assert reloaded2.status == "outbid"
    assert reloaded2.alert_dismissed is False
    assert len(bot.sent) == 2


async def test_dismiss_snapshots_extra_competitors_beyond_top5_and_clears_when_gone(
    db_session: AsyncSession, fake_event_bus: FakeEventBus
) -> None:
    now = datetime(2026, 12, 26, 14, 0, tzinfo=UTC)
    exp = now + timedelta(days=10)
    tracking = TrackingRepository(db_session)
    market_repo = MarketRepository(db_session)
    service = TrackedOrderService(tracking, fake_event_bus, market_repo=market_repo)
    watcher = OrderWatcherService(fake_event_bus)

    order = await tracking.create(
        TrackedOrderCreate(
            item_id="T6_RUNE",
            location_id="1002",
            quality=1,
            auction_type="offer",
            my_price=150_000,
            my_amount=5,
            my_order_id=82001,
        ),
        location_id="1002",
    )
    # Seed 6 competitors below 150_000; only #1..#5 recorded initially, #6 (82016) only in market_orders.
    await market_repo.upsert_orders(
        [
            NormalizedMarketOrder(
                order_id=82011 + i,
                item_id="T6_RUNE",
                location_id="1002",
                quality=1,
                auction_type="offer",
                unit_price=144_000 + i * 1_000,
                amount=1,
                expires_at=exp,
                source="my_client",
            )
            for i in range(6)
        ],
        now=now,
    )
    await tracking.mark_outbid_notified(
        tracked_id=order.id,
        competitor_order_id=82011,
        competitor_price=144_000,
        competitor_amount=1,
        notified_at=now,
        auction_type="offer",
        extra_competitors=[(82012 + i, 145_000 + i * 1_000, 1) for i in range(4)],
    )

    resolved = await service.dismiss_outbid_alert(order.id, now=now)
    assert resolved.reason == "dismissed"

    comp_ids = {
        c.competitor_order_id
        for c in (
            await db_session.execute(
                select(TrackedOrderCompetitor).where(TrackedOrderCompetitor.tracked_order_id == order.id)
            )
        )
        .scalars()
        .all()
    }
    assert 82016 in comp_ids

    # #6 (82016) at 149_000 is now suppressed after reload.
    await watcher.reload_cache(tracking)
    alerts, _ = await watcher.handle_order_upserted(
        OrderUpsertedEvent(
            order_id=82016,
            item_id="T6_RUNE",
            location_id="1002",
            quality=1,
            auction_type="offer",
            unit_price=149_000,
            amount=1,
            source="aodp_nats",
            observed_at=now + timedelta(minutes=1),
            expires_at=exp,
        ),
        repo=tracking,
        market_repo=market_repo,
        now=now + timedelta(minutes=1),
    )
    assert alerts == []

    # When all competitors vanish (aged past freshness window), resolve_cleared_outbids resets alert_dismissed too.
    later = now + timedelta(minutes=45)
    cleared = await service.resolve_cleared_outbids(
        item_id="T6_RUNE",
        location_id="1002",
        auction_type="offer",
        observed_qualities=(1,),
        now=later,
    )
    assert len(cleared) == 1 and cleared[0].reason == "competitor_gone"
    reloaded = await db_session.get(TrackedOrder, order.id)
    assert reloaded is not None
    assert reloaded.status == "active"
    assert reloaded.alert_dismissed is False


async def test_reconcile_pass1_closes_leftover_alert_for_dismissed_order(
    db_session: AsyncSession, fake_event_bus: FakeEventBus
) -> None:
    now = datetime(2026, 12, 26, 14, 0, tzinfo=UTC)
    tracking = TrackingRepository(db_session)
    bot = _TgStubBot()
    notifier = TgNotifierService(
        session_factory=_session_factory(db_session),
        sender=ThrottledTelegramSender(
            bot,  # type: ignore[arg-type]
            min_interval_seconds=0.0,
            per_chat_min_interval_seconds=0.0,
        ),
        allowed_chat_ids=[111],
    )

    order = await tracking.create(
        TrackedOrderCreate(
            item_id="T6_SOUL",
            location_id="3008",
            quality=1,
            auction_type="request",
            my_price=600,
            my_amount=10,
            my_order_id=83001,
        ),
        location_id="3008",
    )
    await tracking.mark_outbid_notified(
        tracked_id=order.id,
        competitor_order_id=83002,
        competitor_price=650,
        competitor_amount=5,
        notified_at=now,
        auction_type="request",
    )
    await tracking.upsert_alert(tracked_id=order.id, chat_id=111, message_id=777, now=now)
    row = await tracking.get_by_id(order.id)
    assert row is not None
    await tracking.dismiss_outbid_alert(row, now=now)

    closed, sent = await notifier.reconcile_alerts()
    assert closed == 1 and sent == 0
    assert bot.deleted == [(111, 777)]
    assert (
        await db_session.execute(select(TrackedOrderAlert).where(TrackedOrderAlert.tracked_order_id == order.id))
    ).scalars().all() == []
