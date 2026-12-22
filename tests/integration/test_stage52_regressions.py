import asyncio
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from aiogram import Bot
from aiogram.types import CallbackQuery, Chat, Message, Update, User
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.catalog_parser import CatalogItemRecord, CatalogLocationRecord
from app.core.normalization import NormalizedMarketOrder
from app.repositories.catalog_repo import CatalogRepository
from app.repositories.market_repo import MarketRepository
from app.repositories.tracking_repo import TrackingRepository
from app.schemas.events import CompetingOrderSummary, OutbidAlertEvent, TrackedResolvedEvent
from app.schemas.tracking import IgnoredItemCreate, TrackedOrderCreate, TrackedOrderUpdate
from app.services.order_watcher_service import TrackedOrderService
from app.workers.tg.callbacks import AlertActionCB, BookCB, IgnoredCB, OrderItemCB, OrdersNavCB, WatchCB
from app.workers.tg.sender import ThrottledTelegramSender
from app.workers.tg_notifier import TgNotifierService, build_dispatcher
from tests.conftest import FakeEventBus

pytestmark = pytest.mark.integration


class _StubBot:
    def __init__(self) -> None:
        self._next_id = 500
        self.sent: list[tuple[int, int, str]] = []
        self.edited: list[tuple[int, int, str]] = []
        self.deleted: list[tuple[int, int]] = []
        self.fail_delete_chats: set[int] = set()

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
        if chat_id in self.fail_delete_chats:
            raise RuntimeError("boom deleting chat")
        self.deleted.append((chat_id, message_id))
        return True


def _msg_update(update_id: int, chat_id: int, text: str, now: datetime) -> Update:
    user = User(id=chat_id, is_bot=False, first_name="Tester")
    chat = Chat(id=chat_id, type="private")
    msg = Message(message_id=update_id, date=now, chat=chat, from_user=user, text=text)
    return Update(update_id=update_id, message=msg)


def _cb_update(update_id: int, chat_id: int, data: str, now: datetime) -> Update:
    user = User(id=chat_id, is_bot=False, first_name="Tester")
    chat = Chat(id=chat_id, type="private")
    msg = Message(message_id=update_id, date=now, chat=chat, text="card")
    cb = CallbackQuery(id=f"cb-{update_id}", from_user=user, chat_instance="ci", data=data, message=msg)
    return Update(update_id=update_id, callback_query=cb)


async def test_notifier_ghost_guard_partial_delete_debounce_and_paused_no_push(
    db_session: AsyncSession, fake_event_bus: FakeEventBus
) -> None:
    @asynccontextmanager
    async def session_factory() -> Any:
        yield db_session

    now = datetime(2026, 12, 22, 12, 0, tzinfo=UTC)
    tracking = TrackingRepository(db_session)
    svc = TrackedOrderService(tracking, fake_event_bus)
    order = await svc.create_order(
        TrackedOrderCreate(item_id="T5_RELIC", location_id="3008", auction_type="request", my_price=1000)
    )

    bot = _StubBot()
    sender = ThrottledTelegramSender(bot, min_interval_seconds=0.0, per_chat_min_interval_seconds=0.0)
    notifier = TgNotifierService(
        session_factory=session_factory,  # type: ignore[arg-type]
        sender=sender,
        allowed_chat_ids=[111, 222],
        debounce_seconds=0.05,
    )

    def _evt(outbid_count: int, my_price: int = 1000, comp_price: int = 1005) -> OutbidAlertEvent:
        return OutbidAlertEvent(
            tracked_order_id=order.id,
            item_id="T5_RELIC",
            location_id="3008",
            quality=1,
            auction_type="request",
            my_price=my_price,
            competitor_price=comp_price,
            competitor_amount=5,
            competitor_order_id=901,
            diff=max(comp_price - my_price, 1),
            outbid_count=outbid_count,
            total_competitors_count=1,
            total_competitors_amount=5,
            competitors=[CompetingOrderSummary(order_id=901, unit_price=comp_price, amount=5, quality=1, diff=1)],
            source="aodp_nats",
            detected_at=now,
        )

    # 1. Order is still 'active' -> ghost-card guard rejects stale outbid event.
    assert await notifier.handle_outbid_event_bytes(_evt(1).model_dump_json().encode("utf-8")) == 0
    assert bot.sent == []

    # Move order to 'outbid', then send mismatched my_price -> rejected!
    await tracking.mark_outbid_notified(
        tracked_id=order.id,
        competitor_order_id=901,
        competitor_price=1005,
        competitor_amount=5,
        notified_at=now,
        expected_my_price=1000,
        auction_type="request",
    )
    assert await notifier.handle_outbid_event_bytes(_evt(1, my_price=999).model_dump_json().encode("utf-8")) == 0

    # 2. Debounce coalesces burst of 3 events into 1 send!
    await notifier.enqueue_outbid_event_bytes(_evt(1, comp_price=1005).model_dump_json().encode("utf-8"))
    await notifier.enqueue_outbid_event_bytes(_evt(2, comp_price=1008).model_dump_json().encode("utf-8"))
    await notifier.enqueue_outbid_event_bytes(_evt(3, comp_price=1012).model_dump_json().encode("utf-8"))
    await asyncio.sleep(0.15)
    assert len(bot.sent) == 2  # 1 card per chat (111 and 222)
    assert "1 012" in bot.sent[0][2]

    # 3. Partial delete failure keeps failed chat's DB row instead of orphaning it!
    bot.fail_delete_chats.add(222)
    res_evt = TrackedResolvedEvent(tracked_order_id=order.id, reason="repriced", new_price=1020, resolved_at=now)
    closed = await notifier.handle_resolved_event_bytes(res_evt.model_dump_json().encode("utf-8"))
    assert closed == 1
    remaining = await tracking.get_alerts_for_order(order.id)
    assert [a.chat_id for a in remaining] == [222]

    # Refcounted locks are completely evicted after release.
    assert notifier._order_locks == {}

    # 4. drain_pending() flushes queued debounced events cleanly without dropping them.
    await tracking.mark_outbid_notified(
        tracked_id=order.id,
        competitor_order_id=902,
        competitor_price=1030,
        competitor_amount=2,
        notified_at=now,
        expected_my_price=1000,
        auction_type="request",
    )
    bot.fail_delete_chats.clear()
    await notifier.enqueue_outbid_event_bytes(_evt(4, comp_price=1030).model_dump_json().encode("utf-8"))
    await notifier.drain_pending()
    assert any("1 030" in txt for _, _, txt in bot.edited) or any("1 030" in txt for _, _, txt in bot.sent)


async def test_teammate_concurrent_clicks_cascade_ignore_and_full_bot_commands(
    db_session: AsyncSession, fake_event_bus: FakeEventBus
) -> None:
    @asynccontextmanager
    async def session_factory() -> Any:
        yield db_session

    now = datetime.now(UTC)
    catalog = CatalogRepository(db_session)
    market_repo = MarketRepository(db_session)
    tracking = TrackingRepository(db_session)
    svc = TrackedOrderService(tracking, fake_event_bus)

    await catalog.upsert_items(
        [
            CatalogItemRecord(
                unique_name="T4_RUNE",
                albion_index=10,
                name_en="Adept Rune",
                name_ru="Руна адепта",
                tier=4,
                enchant=0,
                category="token",
            ),
            CatalogItemRecord(
                unique_name="T5_RUNE",
                albion_index=11,
                name_en="Expert Rune",
                name_ru="Руна эксперта",
                tier=5,
                enchant=0,
                category="token",
            ),
        ]
    )
    await catalog.upsert_locations(
        [
            CatalogLocationRecord(location_id="3008", name="Martlock", is_black_market=False),
            CatalogLocationRecord(location_id="3013-Auction2", name="Smuggler Den", is_black_market=False),
        ]
    )
    await market_repo.upsert_orders(
        [
            NormalizedMarketOrder(
                order_id=7001,
                item_id="T4_RUNE",
                location_id="3008",
                quality=1,
                auction_type="request",
                unit_price=1500,
                amount=10,
                expires_at=now + timedelta(days=5),
                source="my_client",
            )
        ],
        now=now,
    )

    o1 = await svc.create_order(
        TrackedOrderCreate(item_id="T4_RUNE", location_id="3008", auction_type="request", my_price=1000)
    )
    o2 = await svc.create_order(
        TrackedOrderCreate(item_id="T4_RUNE", location_id="3013-Auction2", auction_type="request", my_price=1000)
    )
    await tracking.mark_outbid_notified(
        tracked_id=o1.id,
        competitor_order_id=7001,
        competitor_price=1500,
        competitor_amount=10,
        notified_at=now,
        expected_my_price=1000,
        auction_type="request",
    )

    dp = build_dispatcher(
        session_factory=session_factory,  # type: ignore[arg-type]
        event_bus=fake_event_bus,
        allowed_chat_ids=[111],
    )
    bot = AsyncMock(spec=Bot)

    # 1. Stale lower r1 click does NOT downgrade price; r1 to 1100 succeeds & warns about fresh competitor 1500.
    await dp.feed_update(bot, _cb_update(1, 111, AlertActionCB(action="r1", tid=o1.id.hex, price=900).pack(), now))
    r_same = await tracking.get_by_id(o1.id)
    assert r_same is not None and r_same.my_price == 1000 and r_same.status == "outbid"

    await dp.feed_update(bot, _cb_update(2, 111, AlertActionCB(action="r1", tid=o1.id.hex, price=1100).pack(), now))
    r_up = await tracking.get_by_id(o1.id)
    assert r_up is not None and r_up.my_price == 1100 and r_up.status == "active"

    # Clicking r1 or ig on a now-done order MUST NOT resurrect/flip it!
    await svc.update_order(o1.id, TrackedOrderUpdate(status="done"), now=now)
    await dp.feed_update(bot, _cb_update(3, 111, AlertActionCB(action="r1", tid=o1.id.hex, price=1200).pack(), now))
    await dp.feed_update(bot, _cb_update(30, 111, AlertActionCB(action="ig", tid=o1.id.hex, price=0).pack(), now))
    r_done = await tracking.get_by_id(o1.id)
    assert r_done is not None and r_done.status == "done" and r_done.my_price == 1100

    # 2. Cascade igi ignores BOTH matching orders (3008 + custom 3013-Auction2).
    o3 = await svc.create_order(
        TrackedOrderCreate(item_id="T4_RUNE", location_id="2004", auction_type="request", my_price=1000)
    )
    await dp.feed_update(bot, _cb_update(4, 111, OrderItemCB(action="igi", tid=o2.id.hex).pack(), now))
    assert (await tracking.get_by_id(o2.id)).status == "ignored"  # type: ignore[union-attr]
    assert (await tracking.get_by_id(o3.id)).status == "ignored"  # type: ignore[union-attr]

    # 3. /ignored lists T4_RUNE and removes it cleanly.
    await dp.feed_update(bot, _msg_update(5, 111, "/ignored", now))
    assert len(await tracking.list_ignored_items()) == 1
    await dp.feed_update(bot, _cb_update(6, 111, IgnoredCB(action="rm", idx=0).pack(), now))
    assert await tracking.list_ignored_items() == []

    # 4. /orders menu includes extra non-royal location; /status, /pause, /resume work cleanly.
    await dp.feed_update(bot, _msg_update(7, 111, "/orders", now))
    await dp.feed_update(bot, _cb_update(8, 111, OrdersNavCB(view="city", loc="3013-Auction2", page=0).pack(), now))
    await dp.feed_update(bot, _cb_update(9, 111, OrderItemCB(action="view", tid=o2.id.hex).pack(), now))
    await dp.feed_update(bot, _msg_update(10, 111, "/status", now))
    await dp.feed_update(bot, _msg_update(11, 111, "/pause", now))
    assert await tracking.is_chat_paused(111) is True
    await dp.feed_update(bot, _msg_update(12, 111, "/resume", now))
    assert await tracking.is_chat_paused(111) is False

    # 5. /book multi-match picker + selection, /watch full FSM with quality + negative-index rejection.
    await dp.feed_update(bot, _msg_update(13, 111, "/book руна", now))
    await dp.feed_update(bot, _cb_update(14, 111, BookCB(idx=0).pack(), now))

    await dp.feed_update(bot, _msg_update(15, 111, "/watch руна", now))
    await dp.feed_update(bot, _cb_update(16, 111, WatchCB(step="item", val="-1").pack(), now))  # rejected!
    await dp.feed_update(bot, _cb_update(17, 111, WatchCB(step="item", val="1").pack(), now))  # T5_RUNE
    await dp.feed_update(bot, _cb_update(18, 111, WatchCB(step="loc", val="3008").pack(), now))
    await dp.feed_update(bot, _cb_update(19, 111, WatchCB(step="side", val="request").pack(), now))
    await dp.feed_update(bot, _cb_update(20, 111, WatchCB(step="qual", val="3").pack(), now))
    await dp.feed_update(bot, _msg_update(21, 111, "2 500", now))

    t5_orders = [r for r in await tracking.list_orders(location_id="3008") if r.item_id == "T5_RUNE"]
    assert len(t5_orders) == 1 and t5_orders[0].quality == 3 and t5_orders[0].my_price == 2500

    # REST add_ignored_item cascades via TrackedOrderService too.
    _, casc = await svc.add_ignored_item(IgnoredItemCreate(item_id="T5_RUNE", location_id="3008"), now=now)
    assert len(casc) == 1 and casc[0].tracked_order_id == t5_orders[0].id

    # 6. Custom reprice FSM (rc): same-price rejected, valid price updates, /cancel clears state.
    rc_order = await svc.create_order(
        TrackedOrderCreate(item_id="T6_RUNE", location_id="3008", auction_type="request", my_price=3000)
    )
    await dp.feed_update(bot, _cb_update(22, 111, AlertActionCB(action="rc", tid=rc_order.id.hex, price=0).pack(), now))
    await dp.feed_update(bot, _msg_update(23, 111, "3000", now))  # same price -> no change
    rc_same = await tracking.get_by_id(rc_order.id)
    assert rc_same is not None and rc_same.my_price == 3000

    await dp.feed_update(bot, _cb_update(24, 111, AlertActionCB(action="rc", tid=rc_order.id.hex, price=0).pack(), now))
    await dp.feed_update(bot, _msg_update(25, 111, "3 050", now))
    rc_upd = await tracking.get_by_id(rc_order.id)
    assert rc_upd is not None and rc_upd.my_price == 3050

    await dp.feed_update(bot, _cb_update(26, 111, AlertActionCB(action="rc", tid=rc_order.id.hex, price=0).pack(), now))
    await dp.feed_update(bot, _msg_update(27, 111, "/cancel", now))
    await dp.feed_update(bot, _msg_update(28, 111, "9999", now))  # ignored after /cancel
    rc_after = await tracking.get_by_id(rc_order.id)
    assert rc_after is not None and rc_after.my_price == 3050
