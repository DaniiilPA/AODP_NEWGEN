"""Stage 5.6 regression tests for ghost pruning, enchant search, and team Telegram UX."""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from aiogram.exceptions import TelegramForbiddenError
from aiogram.methods import AnswerCallbackQuery, DeleteMessage, EditMessageText, SendMessage
from aiogram.types import CallbackQuery, Chat, Message, Update, User
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.catalog_parser import CatalogItemRecord
from app.core.normalization import NormalizedMarketOrder
from app.db.models.market import MarketOrder
from app.repositories.catalog_repo import CatalogRepository
from app.repositories.market_repo import MarketRepository
from app.repositories.tracking_repo import TrackingRepository
from app.schemas.aodp import RawMarketOrderPayload
from app.schemas.events import CompetingOrderSummary, OrderUpsertedEvent, OutbidAlertEvent
from app.schemas.tracking import TrackedOrderCreate, TrackedOrderUpdate
from app.services.ingest_service import IngestService
from app.services.order_watcher_service import OrderWatcherService, TrackedOrderService
from app.workers.tg.callbacks import AlertActionCB, IgnoredCB, OrderItemCB, OrdersNavCB, WatchCB
from app.workers.tg.fsm import parse_silver_input
from app.workers.tg.sender import ThrottledTelegramSender
from app.workers.tg_notifier import TgNotifierService, build_dispatcher
from tests.conftest import FakeEventBus

pytestmark = pytest.mark.integration


class _StubBot:
    id = 42

    def __init__(self) -> None:
        self._next_id = 200
        self.sent: list[tuple[int, int, str]] = []
        self.edited: list[tuple[int, int, str]] = []
        self.deleted: list[tuple[int, int]] = []
        self.answers: list[tuple[str, bool]] = []
        self.markups: list[Any] = []
        self.forbidden_chats: set[int] = set()

    async def usernames(self) -> tuple[str, ...]:
        return ("MyBot",)

    async def __call__(self, method: Any, request_timeout: int | None = None) -> Any:
        if isinstance(method, SendMessage):
            self._next_id += 1
            self.sent.append((int(method.chat_id), self._next_id, method.text))
            self.markups.append(method.reply_markup)
            return Message(
                message_id=self._next_id,
                date=datetime.now(UTC),
                chat=Chat(id=int(method.chat_id), type="private"),
                text=method.text,
            )
        if isinstance(method, EditMessageText):
            mid = int(method.message_id) if method.message_id is not None else 0
            cid = int(method.chat_id) if method.chat_id is not None else 0
            self.edited.append((cid, mid, method.text))
            self.markups.append(method.reply_markup)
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
        if chat_id in self.forbidden_chats:
            raise TelegramForbiddenError(method=SendMessage(chat_id=chat_id, text=text), message="Forbidden: blocked")
        self._next_id += 1
        self.sent.append((chat_id, self._next_id, text))
        return SimpleNamespace(message_id=self._next_id)

    async def edit_message_text(
        self, text: str, *, chat_id: int, message_id: int, parse_mode: str | None = None, reply_markup: Any = None
    ) -> Any:
        self.edited.append((chat_id, message_id, text))
        return True

    async def delete_message(self, *, chat_id: int, message_id: int) -> bool:
        if chat_id in self.forbidden_chats:
            raise TelegramForbiddenError(
                method=DeleteMessage(chat_id=chat_id, message_id=message_id), message="Forbidden: blocked"
            )
        self.deleted.append((chat_id, message_id))
        return True


def _msg_update(update_id: int, chat_id: int, text: str, now: datetime) -> Update:
    user = User(id=chat_id, is_bot=False, first_name="Tester")
    chat = Chat(id=chat_id, type="private")
    msg = Message(message_id=update_id, date=now, chat=chat, from_user=user, text=text)
    return Update(update_id=update_id, message=msg)


def _cb_update(update_id: int, chat_id: int, data: str, now: datetime, *, message_id: int | None = None) -> Update:
    user = User(id=chat_id, is_bot=False, first_name="Tester")
    chat = Chat(id=chat_id, type="private")
    mid = message_id if message_id is not None else update_id
    msg = Message(message_id=mid, date=now, chat=chat, text="card")
    cb = CallbackQuery(id=f"cb-{update_id}", from_user=user, chat_instance="ci", data=data, message=msg)
    return Update(update_id=update_id, callback_query=cb)


async def test_ghost_pruning_and_provably_newer_nats_override(
    db_session: AsyncSession, fake_event_bus: FakeEventBus
) -> None:
    now = datetime(2026, 12, 24, 12, 0, tzinfo=UTC)
    market_repo = MarketRepository(db_session)
    ingest = IngestService(market_repo, CatalogRepository(db_session), fake_event_bus)

    # Seed old ghost order (20s old), recent page-1 order (5s old), and fresh my_client order.
    exp = now + timedelta(days=5)
    await market_repo.upsert_orders(
        [
            NormalizedMarketOrder(
                order_id=71001,
                item_id="T5_RELIC",
                location_id="3008",
                quality=1,
                auction_type="request",
                unit_price=10_500,
                amount=5,
                expires_at=exp,
                source="aodp_nats",
            ),
        ],
        now=now - timedelta(seconds=20),
    )
    await market_repo.upsert_orders(
        [
            NormalizedMarketOrder(
                order_id=71002,
                item_id="T5_RELIC",
                location_id="3008",
                quality=1,
                auction_type="request",
                unit_price=10_400,
                amount=3,
                expires_at=exp,
                source="aodp_nats",
            ),
        ],
        now=now - timedelta(seconds=5),
    )

    # Single-scope my_client scan sees only 71003 -> prunes 71001 (ghost >15s), keeps 71002 (<15s page-1).
    scan = RawMarketOrderPayload(
        Id=71003,
        ItemTypeId="T5_RELIC",
        LocationId="3008",
        QualityLevel=1,
        UnitPriceSilver=100_010_000,
        Amount=10,
        AuctionType="request",
        Expires=exp.isoformat(),
    )
    await ingest.ingest_orders([scan], source="my_client", now=now)
    assert await db_session.get(MarketOrder, 71001) is None
    assert await db_session.get(MarketOrder, 71002) is not None
    assert await db_session.get(MarketOrder, 71003) is not None

    # Stale NATS (same expires_at, same amount) is still blocked by my_client priority window.
    stale = scan.model_copy(update={"UnitPriceSilver": 9_999})
    _, p_stale = await ingest.ingest_orders([stale], source="aodp_nats", now=now + timedelta(minutes=1))
    assert p_stale == []

    # Provably newer NATS edit (expires_at pushed forward) MUST override fresh my_client immediately!
    newer_exp = scan.model_copy(update={"UnitPriceSilver": 10_005, "Expires": (exp + timedelta(minutes=2)).isoformat()})
    _, p_edit = await ingest.ingest_orders([newer_exp], source="aodp_nats", now=now + timedelta(minutes=2))
    assert len(p_edit) == 1 and p_edit[0].unit_price == 10_005

    # Provably newer partial fill (same expires_at, strictly lower amount) MUST also override!
    partial = newer_exp.model_copy(update={"Amount": 7})
    _, p_fill = await ingest.ingest_orders([partial], source="aodp_nats", now=now + timedelta(minutes=3))
    assert len(p_fill) == 1 and p_fill[0].amount == 7

    # Exact-quality filter scan (Q3 only) MUST NOT delete live Q1 orders!
    q3_scan = RawMarketOrderPayload(
        Id=71004,
        ItemTypeId="T5_RELIC",
        LocationId="3008",
        QualityLevel=3,
        UnitPriceSilver=100_020_000,
        Amount=2,
        AuctionType="request",
        Expires=exp.isoformat(),
    )
    await ingest.ingest_orders([q3_scan], source="my_client", now=now + timedelta(minutes=4))
    assert await db_session.get(MarketOrder, 71002) is not None
    assert await db_session.get(MarketOrder, 71003) is not None

    # Page-2 scan (10+ fresher strictly better my_client orders exist) MUST NOT wipe page-1 leaders!
    page1_orders = [
        NormalizedMarketOrder(
            order_id=71100 + i,
            item_id="T6_RUNE",
            location_id="3008",
            quality=1,
            auction_type="request",
            unit_price=20_000 - i,
            amount=10,
            expires_at=exp,
            source="my_client",
        )
        for i in range(12)
    ]
    await market_repo.upsert_orders(page1_orders, now=now + timedelta(minutes=5))
    page2_scan = RawMarketOrderPayload(
        Id=71200,
        ItemTypeId="T6_RUNE",
        LocationId="3008",
        QualityLevel=1,
        UnitPriceSilver=190_000_000,
        Amount=5,
        AuctionType="request",
        Expires=exp.isoformat(),
    )
    await ingest.ingest_orders([page2_scan], source="my_client", now=now + timedelta(minutes=6))
    for i in range(12):
        assert await db_session.get(MarketOrder, 71100 + i) is not None


async def test_teammate_sync_resets_outbid_done_deletes_market_and_seen_top_rows(
    db_session: AsyncSession, fake_event_bus: FakeEventBus
) -> None:
    now = datetime(2026, 12, 24, 12, 0, tzinfo=UTC)
    tracking = TrackingRepository(db_session)
    market_repo = MarketRepository(db_session)
    svc = TrackedOrderService(tracking, fake_event_bus)

    # 1. CharA outbid solely by CharB's unsynced order 72002 -> syncing CharB auto-resets CharA + emits resolved!
    char_a = await svc.create_order(
        TrackedOrderCreate(
            item_id="T6_RELIC",
            location_id="3008",
            auction_type="request",
            my_price=1000,
            my_order_id=72001,
            character_name="CharA",
        )
    )
    await tracking.mark_outbid_notified(
        tracked_id=char_a.id,
        competitor_order_id=72002,
        competitor_price=1005,
        competitor_amount=2,
        notified_at=now,
        expected_my_price=1000,
        auction_type="request",
    )
    _, resolved = await svc.sync_my_orders(
        auction_type="request",
        character_name="CharB",
        location_id="3008",
        is_full_snapshot=False,
        raw_orders=[
            RawMarketOrderPayload(
                Id=72002,
                ItemTypeId="T6_RELIC",
                LocationId="3008",
                QualityLevel=1,
                UnitPriceSilver=10_050_000,
                Amount=2,
                AuctionType="request",
                Expires=(now + timedelta(days=5)).isoformat(),
            )
        ],
        now=now + timedelta(seconds=5),
    )
    a_after = await tracking.get_by_id(char_a.id)
    assert a_after is not None and a_after.status == "active" and a_after.outbid_count == 0
    assert any(e.tracked_order_id == char_a.id and e.reason == "closed" for e in resolved)

    # 2. Marking done deletes my_order_id from market_orders immediately.
    await market_repo.upsert_orders(
        [
            NormalizedMarketOrder(
                order_id=72001,
                item_id="T6_RELIC",
                location_id="3008",
                quality=1,
                auction_type="request",
                unit_price=1000,
                amount=1,
                expires_at=now + timedelta(days=5),
                source="my_client",
            )
        ],
        now=now,
    )
    await svc.update_order(char_a.id, TrackedOrderUpdate(status="done"), now=now)
    assert await db_session.get(MarketOrder, 72001) is None

    # 3. All displayed top_rows are recorded in seen_competitors so NATS refresh of #2 does NOT inflate outbid_count.
    await market_repo.upsert_orders(
        [
            NormalizedMarketOrder(
                order_id=73001,
                item_id="T5_SOUL",
                location_id="3008",
                quality=1,
                auction_type="request",
                unit_price=2100,
                amount=1,
                expires_at=now + timedelta(days=5),
                source="aodp_nats",
            ),
            NormalizedMarketOrder(
                order_id=73002,
                item_id="T5_SOUL",
                location_id="3008",
                quality=1,
                auction_type="request",
                unit_price=2050,
                amount=4,
                expires_at=now + timedelta(days=5),
                source="aodp_nats",
            ),
        ],
        now=now,
    )
    o_soul = await svc.create_order(
        TrackedOrderCreate(item_id="T5_SOUL", location_id="3008", auction_type="request", my_price=2000)
    )
    watcher = OrderWatcherService(fake_event_bus)
    await watcher.reload_cache(tracking)
    rc_alerts, rc_pending = await watcher.recheck_active_orders_against_market(
        repo=tracking, market_repo=market_repo, now=now
    )
    for upd in rc_pending:
        watcher.apply_cache_update(upd)
    assert len(rc_alerts) == 1 and rc_alerts[0].outbid_count == 1
    refresh_c2, _ = await watcher.handle_order_upserted(
        OrderUpsertedEvent(
            order_id=73002,
            item_id="T5_SOUL",
            location_id="3008",
            quality=1,
            auction_type="request",
            unit_price=2050,
            amount=4,
            source="aodp_nats",
            observed_at=now,
        ),
        repo=tracking,
        market_repo=market_repo,
        now=now,
    )
    assert refresh_c2 == []
    assert (await tracking.get_by_id(o_soul.id)).outbid_count == 1  # type: ignore[union-attr]


async def test_enchant_search_book_partial_fallback_and_team_telegram_ux(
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
                unique_name="T6_ARMOR_LEATHER_SET3@2",
                albion_index=501,
                name_en="Master's Assassin Jacket",
                name_ru="Куртка убийцы мастера",
                tier=6,
                enchant=2,
                category="ARMOR",
            ),
            CatalogItemRecord(
                unique_name="T6_ARMOR_LEATHER_SET3@3",
                albion_index=502,
                name_en="Master's Assassin Jacket",
                name_ru="Куртка убийцы мастера",
                tier=6,
                enchant=3,
                category="ARMOR",
            ),
        ]
    )
    hits = await catalog.search_items("куртка 6.3", limit=5)
    assert [it.unique_name for it in hits] == ["T6_ARMOR_LEATHER_SET3@3"]

    # /book fills missing Sell side from Q4 when Q1 only has Buy, and displays min(updated_at).
    await market_repo.upsert_orders(
        [
            NormalizedMarketOrder(
                order_id=74001,
                item_id="T6_ARMOR_LEATHER_SET3@3",
                location_id="3008",
                quality=1,
                auction_type="request",
                unit_price=100_000,
                amount=1,
                expires_at=now + timedelta(days=5),
                source="aodp_nats",
            )
        ],
        now=now - timedelta(minutes=2),
    )
    await market_repo.upsert_orders(
        [
            NormalizedMarketOrder(
                order_id=74002,
                item_id="T6_ARMOR_LEATHER_SET3@3",
                location_id="3008",
                quality=4,
                auction_type="offer",
                unit_price=250_000,
                amount=1,
                expires_at=now + timedelta(days=5),
                source="aodp_nats",
            )
        ],
        now=now - timedelta(minutes=15),
    )

    dp = build_dispatcher(
        session_factory=session_factory,  # type: ignore[arg-type]
        event_bus=fake_event_bus,
        allowed_chat_ids=[111],
    )
    bot = _StubBot()

    # Unknown Cyrillic /book query returns "Ничего не нашёл" instead of fake empty orderbook.
    await dp.feed_update(bot, _msg_update(1, 111, "/book несуществующийпредмет", now))  # type: ignore[arg-type]
    assert "Ничего не нашёл" in bot.sent[-1][2]

    await dp.feed_update(bot, _msg_update(2, 111, "/book куртка 6.3", now))  # type: ignore[arg-type]
    book_text = bot.sent[-1][2]
    assert "Martlock [все кач.]" in book_text
    assert "250 000" in book_text
    assert "15м назад" in book_text  # min(updated_at) shows stalest displayed price

    # /watch 1-match fast-forwards straight to city picker; stale session rejected early.
    await dp.feed_update(bot, _msg_update(3, 111, "/watch куртка 6.3", now))  # type: ignore[arg-type]
    assert "Выбери город" in bot.sent[-1][2]
    # Global /cancel works and clears /watch session -> next loc click fails fast!
    await dp.feed_update(bot, _msg_update(4, 111, "/cancel", now))  # type: ignore[arg-type]
    assert "Отменено." in bot.sent[-1][2]
    bot.answers.clear()
    await dp.feed_update(bot, _cb_update(5, 111, WatchCB(step="loc", val="3008").pack(), now))  # type: ignore[arg-type]
    assert any("устарела" in txt.lower() and is_alert for txt, is_alert in bot.answers)

    # Global /cancel outside any FSM answers cleanly.
    await dp.feed_update(bot, _msg_update(6, 111, "/cancel@MyBot", now))  # type: ignore[arg-type]
    assert "Нет активного ввода" in bot.sent[-1][2]

    # Teammate original_price race guard on [✏️ Своя цена] + "отмена" word cancels RepriceState.
    order = await svc.create_order(
        TrackedOrderCreate(
            item_id="T6_ARMOR_LEATHER_SET3@3", location_id="3008", auction_type="request", my_price=10_000
        )
    )
    await dp.feed_update(bot, _cb_update(7, 111, AlertActionCB(action="rc", tid=order.id.hex, price=0).pack(), now))  # type: ignore[arg-type]
    await dp.feed_update(bot, _msg_update(80, 111, "отмена", now))  # type: ignore[arg-type]
    assert "Отменено." in bot.sent[-1][2]
    await dp.feed_update(bot, _cb_update(81, 111, AlertActionCB(action="rc", tid=order.id.hex, price=0).pack(), now))  # type: ignore[arg-type]
    await svc.update_order(order.id, TrackedOrderUpdate(my_price=10_600), now=now)  # teammate repriced!
    await dp.feed_update(bot, _msg_update(8, 111, "10\u00a0550", now))  # type: ignore[arg-type]
    assert (await tracking.get_by_id(order.id)).my_price == 10_600  # type: ignore[union-attr]
    assert "Тиммейт уже изменил цену" in bot.sent[-1][2]
    assert parse_silver_input("10\u00a0550,000") == 10_550_000

    # /orders per-city ignore (igc) ignores ONLY Martlock, leaving Bridgewatch active; back button preserves city/page.
    o_bw = await svc.create_order(
        TrackedOrderCreate(
            item_id="T6_ARMOR_LEATHER_SET3@3", location_id="2004", auction_type="request", my_price=10_000
        )
    )
    await dp.feed_update(bot, _cb_update(9, 111, OrdersNavCB(view="city", loc="3008", page=0).pack(), now))  # type: ignore[arg-type]
    await dp.feed_update(bot, _cb_update(10, 111, OrderItemCB(action="igc", tid=order.id.hex).pack(), now))  # type: ignore[arg-type]
    assert (await tracking.get_by_id(order.id)).status == "ignored"  # type: ignore[union-attr]
    assert (await tracking.get_by_id(o_bw.id)).status == "active"  # type: ignore[union-attr]
    assert "city:3008:0" in (bot.markups[-1].inline_keyboard[-1][0].callback_data or "")

    # /ignored pagination (>8 items) renders nav row and isolates message_id.
    for i in range(9):
        await tracking.add_ignored_item(item_id=f"T4_IGN_{i}", location_id="3008", now=now)
    await dp.feed_update(bot, _msg_update(11, 111, "/ignored", now))  # type: ignore[arg-type]
    ig_msg_id = bot.sent[-1][1]
    assert "Стр. 1 / 2" in bot.sent[-1][2]
    await dp.feed_update(
        bot, _cb_update(12, 111, IgnoredCB(action="pg", idx=0, page=1).pack(), now, message_id=ig_msg_id)
    )  # type: ignore[arg-type]
    assert "Стр. 2 / 2" in bot.edited[-1][2]


async def test_notifier_forbidden_cooldown_outbid_regression_guard_and_stored_comps_fallback(
    db_session: AsyncSession, fake_event_bus: FakeEventBus
) -> None:
    @asynccontextmanager
    async def session_factory() -> Any:
        yield db_session

    now = datetime.now(UTC)
    tracking = TrackingRepository(db_session)
    svc = TrackedOrderService(tracking, fake_event_bus)

    order = await svc.create_order(
        TrackedOrderCreate(item_id="T5_RELIC", location_id="3008", auction_type="request", my_price=1000)
    )
    # Mark outbid twice with real competitor rows aged >30m (absent from market_orders).
    await tracking.mark_outbid_notified(
        tracked_id=order.id,
        competitor_order_id=75001,
        competitor_price=1200,
        competitor_amount=20,
        notified_at=now - timedelta(hours=2),
        expected_my_price=1000,
        auction_type="request",
        extra_competitors=[(75002, 1150, 35)],
    )
    await tracking.mark_outbid_notified(
        tracked_id=order.id,
        competitor_order_id=75003,
        competitor_price=1250,
        competitor_amount=10,
        notified_at=now - timedelta(hours=2),
        expected_my_price=1000,
        auction_type="request",
    )

    # Also add a teammate's own order ID into stored competitors; reconcile fallback MUST exclude own_ids.
    await svc.create_order(
        TrackedOrderCreate(
            item_id="T5_RELIC",
            location_id="3008",
            auction_type="request",
            my_price=1240,
            my_order_id=75004,
            character_name="Teammate",
        )
    )
    await tracking.mark_outbid_notified(
        tracked_id=order.id,
        competitor_order_id=75004,
        competitor_price=1240,
        competitor_amount=99,
        notified_at=now - timedelta(hours=2),
        expected_my_price=1000,
        auction_type="request",
    )

    bot = _StubBot()
    bot.forbidden_chats.add(222)
    sender = ThrottledTelegramSender(bot, min_interval_seconds=0.0, per_chat_min_interval_seconds=0.0)
    notifier = TgNotifierService(
        session_factory=session_factory,  # type: ignore[arg-type]
        sender=sender,
        allowed_chat_ids=[111, 222],
    )

    # Reconcile delivers real competitor totals (3 orders / 65 units, excluding own 75004) to 111 and marks 222 unreachable.
    _, sent = await notifier.reconcile_alerts()
    assert sent == 1
    assert 222 in notifier._unreachable_until
    card_text = bot.sent[0][2]
    assert "3 шт." in card_text and "65 ед." in card_text

    # Older outbid_count (1 < 2) MUST NOT regress the live alert card.
    stale_evt = OutbidAlertEvent(
        tracked_order_id=order.id,
        item_id="T5_RELIC",
        location_id="3008",
        quality=1,
        auction_type="request",
        my_price=1000,
        competitor_price=1200,
        competitor_amount=20,
        competitor_order_id=75001,
        diff=200,
        outbid_count=1,
        total_competitors_count=1,
        total_competitors_amount=20,
        competitors=[CompetingOrderSummary(order_id=75001, unit_price=1200, amount=20, quality=1, diff=200)],
        source="aodp_nats",
        detected_at=now,
    )
    assert await notifier.handle_outbid_event_bytes(stale_evt.model_dump_json().encode("utf-8")) == 0
