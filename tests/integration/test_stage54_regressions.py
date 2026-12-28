"""Stage 5.4 regression tests for gameplay pipeline logic, reconciliation, and bot UX."""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from aiogram import Bot
from aiogram.methods import AnswerCallbackQuery, DeleteMessage, EditMessageText, SendMessage
from aiogram.types import CallbackQuery, Chat, InaccessibleMessage, Message, Update, User
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.catalog_parser import CatalogItemRecord
from app.core.normalization import NormalizedMarketOrder
from app.repositories.catalog_repo import CatalogRepository
from app.repositories.market_repo import MarketRepository
from app.repositories.tracking_repo import TrackingRepository
from app.schemas.aodp import RawMarketOrderPayload
from app.schemas.events import (
    SUBJECT_ALERT_OUTBID,
    SUBJECT_TRACKED_CHANGED,
    CompetingOrderSummary,
    OrderUpsertedEvent,
    OutbidAlertEvent,
    TrackedChangedEvent,
    TrackedResolvedEvent,
)
from app.schemas.tracking import IgnoredItemCreate, TrackedOrderCreate, TrackedOrderUpdate
from app.services.order_watcher_service import OrderWatcherService, TrackedOrderService
from app.workers.order_watcher import OrderWatcherWorker
from app.workers.tg.callbacks import AlertActionCB, BookCB, OrderItemCB, OrdersNavCB
from app.workers.tg.sender import ThrottledTelegramSender
from app.workers.tg_notifier import TgNotifierService, build_dispatcher
from tests.conftest import FakeEventBus

pytestmark = pytest.mark.integration


class _StubBot:
    id = 42

    def __init__(self) -> None:
        self._next_id = 100
        self.sent: list[tuple[int, int, str]] = []
        self.edited: list[tuple[int, int, str]] = []
        self.deleted: list[tuple[int, int]] = []
        self.answers: list[tuple[str, bool]] = []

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
            mid = int(method.message_id) if method.message_id is not None else 0
            cid = int(method.chat_id) if method.chat_id is not None else 0
            self.edited.append((cid, mid, method.text))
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

    async def answer_callback_query(
        self, callback_query_id: str, text: str | None = None, show_alert: bool | None = None, **kwargs: Any
    ) -> bool:
        self.answers.append((text or "", bool(show_alert)))
        return True


def _raw_order(
    order_id: int,
    *,
    item_id: str = "T5_RELIC",
    location_id: str = "3008",
    price_scaled: int = 10_000_000,
    amount: int = 10,
    auction_type: str = "request",
    quality: int = 1,
) -> RawMarketOrderPayload:
    return RawMarketOrderPayload(
        Id=order_id,
        ItemTypeId=item_id,
        LocationId=location_id,
        QualityLevel=quality,
        UnitPriceSilver=price_scaled,
        Amount=amount,
        AuctionType=auction_type,  # type: ignore[arg-type]
        Expires="2027-01-20T12:00:00",
    )


def _msg_update(update_id: int, chat_id: int, text: str, now: datetime) -> Update:
    user = User(id=chat_id, is_bot=False, first_name="Tester")
    chat = Chat(id=chat_id, type="private")
    msg = Message(message_id=update_id, date=now, chat=chat, from_user=user, text=text)
    return Update(update_id=update_id, message=msg)


def _cb_update(
    update_id: int,
    chat_id: int,
    data: str,
    now: datetime,
    *,
    message_id: int | None = None,
    inaccessible: bool = False,
) -> Update:
    user = User(id=chat_id, is_bot=False, first_name="Tester")
    chat = Chat(id=chat_id, type="private")
    mid = message_id if message_id is not None else update_id
    msg: Message | InaccessibleMessage = (
        InaccessibleMessage(chat=chat, message_id=mid, date=0)
        if inaccessible
        else Message(message_id=mid, date=now, chat=chat, text="card")
    )
    cb = CallbackQuery(id=f"cb-{update_id}", from_user=user, chat_instance="ci", data=data, message=msg)
    return Update(update_id=update_id, callback_query=cb)


async def test_adopted_manual_order_becomes_auto_sync_and_closes_on_reprice(
    db_session: AsyncSession, fake_event_bus: FakeEventBus
) -> None:
    now = datetime(2026, 12, 22, 12, 0, tzinfo=UTC)
    tracking = TrackingRepository(db_session)
    svc = TrackedOrderService(tracking, fake_event_bus)

    manual = await svc.create_order(
        TrackedOrderCreate(
            item_id="T5_RELIC",
            location_id="3008",
            quality=1,
            auction_type="request",
            my_price=1000,
            character_name="P1",
        )
    )
    assert manual.origin == "manual"

    # First sync adopts the manual order and promotes origin -> 'auto_sync'.
    await svc.sync_my_orders(
        auction_type="request",
        character_name="P1",
        location_id="3008",
        is_full_snapshot=True,
        raw_orders=[_raw_order(5001, item_id="T5_RELIC", location_id="3008", price_scaled=10_000_000)],
        now=now,
    )
    adopted = await tracking.get_by_id(manual.id)
    assert adopted is not None and adopted.my_order_id == 5001 and adopted.origin == "auto_sync"

    # In-game reprice issues a new Albion OrderId (5002) -> full snapshot closes 5001 cleanly without zombies!
    res, resolved = await svc.sync_my_orders(
        auction_type="request",
        character_name="P1",
        location_id="3008",
        is_full_snapshot=True,
        raw_orders=[_raw_order(5002, item_id="T5_RELIC", location_id="3008", price_scaled=10_500_000)],
        now=now + timedelta(minutes=5),
    )
    assert res.closed == 1
    assert len(resolved) == 1 and resolved[0].tracked_order_id == manual.id and resolved[0].reason == "closed"

    old_row = await tracking.get_by_id(manual.id)
    assert old_row is not None and old_row.status == "done"
    active_orders = await tracking.list_orders(status="active", location_id="3008")
    assert [r.my_order_id for r in active_orders] == [5002]


async def test_recheck_active_orders_and_sync_last_notified_price(
    db_session: AsyncSession, fake_event_bus: FakeEventBus
) -> None:
    @asynccontextmanager
    async def session_factory() -> Any:
        yield db_session

    now = datetime.now(UTC)
    tracking = TrackingRepository(db_session)
    market_repo = MarketRepository(db_session)
    svc = TrackedOrderService(tracking, fake_event_bus)

    # Seed two fresh competitors (1100 and 1250) BEFORE creating the tracked order.
    await market_repo.upsert_orders(
        [
            NormalizedMarketOrder(
                order_id=6101,
                item_id="T6_SOUL",
                location_id="3008",
                quality=1,
                auction_type="request",
                unit_price=1100,
                amount=5,
                expires_at=now + timedelta(days=5),
                source="aodp_nats",
            ),
            NormalizedMarketOrder(
                order_id=6102,
                item_id="T6_SOUL",
                location_id="3008",
                quality=1,
                auction_type="request",
                unit_price=1250,
                amount=3,
                expires_at=now + timedelta(days=5),
                source="my_client",
            ),
        ],
        now=now - timedelta(minutes=1),
    )
    order = await svc.create_order(
        TrackedOrderCreate(item_id="T6_SOUL", location_id="3008", auction_type="request", my_price=1000)
    )

    # handle_tracked_changed_bytes reloads AND rechecks active orders -> immediate OutbidAlertEvent!
    worker = OrderWatcherWorker(session_factory=session_factory, event_bus=fake_event_bus)  # type: ignore[arg-type]
    changed_bytes = TrackedChangedEvent(reason="tg_watch_created", changed_at=now).model_dump_json().encode("utf-8")
    await worker.handle_tracked_changed_bytes(changed_bytes)

    outbid_msgs = [payload for subj, payload in fake_event_bus.published if subj == SUBJECT_ALERT_OUTBID]
    assert len(outbid_msgs) == 1
    assert outbid_msgs[0].competitor_price == 1250
    refreshed = await tracking.get_by_id(order.id)
    assert refreshed is not None and refreshed.status == "outbid" and refreshed.last_notified_price == 1250

    # Also verify handle_order_upserted syncs last_notified_price with best_competitor_price (1250), not trigger (1050).
    o2 = await svc.create_order(
        TrackedOrderCreate(item_id="T6_SOUL", location_id="3008", auction_type="request", my_price=1020)
    )
    watcher = OrderWatcherService(fake_event_bus)
    await watcher.reload_cache(tracking)
    evt = OrderUpsertedEvent(
        order_id=6103,
        item_id="T6_SOUL",
        location_id="3008",
        quality=1,
        auction_type="request",
        unit_price=1050,
        amount=1,
        source="aodp_nats",
        observed_at=now,
    )
    alerts, pend = await watcher.handle_order_upserted(evt, repo=tracking, market_repo=market_repo, now=now)
    watcher.apply_cache_update(pend)
    o2_alerts = [a for a in alerts if a.tracked_order_id == o2.id]
    assert len(o2_alerts) == 1 and o2_alerts[0].competitor_price == 1250
    o2_db = await tracking.get_by_id(o2.id)
    assert o2_db is not None and o2_db.last_notified_price == 1250

    # Verify recheck_active_orders_against_market skips an uncached own order returned as top_rows[0].
    own_teammate = await svc.create_order(
        TrackedOrderCreate(
            item_id="T6_SOUL",
            location_id="3008",
            auction_type="request",
            my_price=1400,
            my_order_id=6199,
            character_name="Alt2",
        )
    )
    await market_repo.upsert_orders(
        [
            NormalizedMarketOrder(
                order_id=6199,
                item_id="T6_SOUL",
                location_id="3008",
                quality=1,
                auction_type="request",
                unit_price=1400,
                amount=1,
                expires_at=now + timedelta(days=5),
                source="my_client",
            )
        ],
        now=now,
    )
    o3 = await svc.create_order(
        TrackedOrderCreate(item_id="T6_SOUL", location_id="3008", auction_type="request", my_price=1300)
    )
    # Manually load cache WITHOUT 6199 in _own_order_ids to simulate async race.
    fresh_watcher = OrderWatcherService(fake_event_bus)
    await fresh_watcher.reload_cache(tracking)
    fresh_watcher._own_order_ids = frozenset()
    rc_alerts, _ = await fresh_watcher.recheck_active_orders_against_market(
        repo=tracking, market_repo=market_repo, now=now
    )
    assert all(a.tracked_order_id != o3.id for a in rc_alerts)
    assert own_teammate.id != o3.id


async def test_delete_order_closes_cards_and_integrity_error_cleans_loop(
    db_session: AsyncSession, fake_event_bus: FakeEventBus
) -> None:
    @asynccontextmanager
    async def session_factory() -> Any:
        yield db_session

    now = datetime.now(UTC)
    tracking = TrackingRepository(db_session)
    svc = TrackedOrderService(tracking, fake_event_bus)
    order = await svc.create_order(
        TrackedOrderCreate(item_id="T5_SOUL", location_id="3008", auction_type="request", my_price=1000)
    )
    await tracking.upsert_alert(tracked_id=order.id, chat_id=111, message_id=701, now=now)
    await tracking.upsert_alert(tracked_id=order.id, chat_id=222, message_id=702, now=now)

    # DELETE captures alert_targets BEFORE ON DELETE CASCADE wipes tracked_order_alerts.
    resolved_evt = await svc.delete_order(order.id, now=now)
    assert set(resolved_evt.alert_targets) == {(111, 701), (222, 702)}
    assert await tracking.get_alerts_for_order(order.id) == []

    bot = _StubBot()
    sender = ThrottledTelegramSender(bot, min_interval_seconds=0.0, per_chat_min_interval_seconds=0.0)
    notifier = TgNotifierService(
        session_factory=session_factory,  # type: ignore[arg-type]
        sender=sender,
        allowed_chat_ids=[111, 222],
    )
    closed = await notifier.handle_resolved_event_bytes(resolved_evt.model_dump_json().encode("utf-8"))
    assert closed == 2
    assert set(bot.deleted) == {(111, 701), (222, 702)}

    # IntegrityError on chat 222 closes chat 111 (sent earlier in the same loop) as well as chat 222.
    order2 = await svc.create_order(
        TrackedOrderCreate(item_id="T5_SOUL", location_id="3008", auction_type="request", my_price=1000)
    )
    await tracking.mark_outbid_notified(
        tracked_id=order2.id,
        competitor_order_id=9901,
        competitor_price=1010,
        competitor_amount=1,
        notified_at=now,
        expected_my_price=1000,
        auction_type="request",
    )
    call_count = 0
    orig_upsert = TrackingRepository.upsert_alert

    async def _fail_second_upsert(self: TrackingRepository, **kwargs: Any) -> None:
        nonlocal call_count
        call_count += 1
        if call_count == 2:
            raise IntegrityError("stmt", {}, Exception("fk violation"))
        await orig_upsert(self, **kwargs)

    bot2 = _StubBot()
    sender2 = ThrottledTelegramSender(bot2, min_interval_seconds=0.0, per_chat_min_interval_seconds=0.0)
    notifier2 = TgNotifierService(
        session_factory=session_factory,  # type: ignore[arg-type]
        sender=sender2,
        allowed_chat_ids=[111, 222],
    )
    outbid_evt = OutbidAlertEvent(
        tracked_order_id=order2.id,
        item_id="T5_SOUL",
        location_id="3008",
        quality=1,
        auction_type="request",
        my_price=1000,
        competitor_price=1010,
        competitor_amount=1,
        competitor_order_id=9901,
        diff=10,
        outbid_count=1,
        total_competitors_count=1,
        total_competitors_amount=1,
        competitors=[CompetingOrderSummary(order_id=9901, unit_price=1010, amount=1, quality=1, diff=10)],
        source="aodp_nats",
        detected_at=now,
    )
    monkeypatch = pytest.MonkeyPatch()
    try:
        monkeypatch.setattr(TrackingRepository, "upsert_alert", _fail_second_upsert)
        delivered = await notifier2.handle_outbid_event_bytes(outbid_evt.model_dump_json().encode("utf-8"))
    finally:
        monkeypatch.undo()
    assert delivered == 0
    assert len(bot2.sent) == 2
    assert len(bot2.deleted) == 2


async def test_reconcile_alerts_closes_stale_and_sends_missing(
    db_session: AsyncSession, fake_event_bus: FakeEventBus
) -> None:
    @asynccontextmanager
    async def session_factory() -> Any:
        yield db_session

    now = datetime.now(UTC)
    tracking = TrackingRepository(db_session)
    market_repo = MarketRepository(db_session)
    svc = TrackedOrderService(tracking, fake_event_bus)

    # Order 1: active in DB but has a stale alert card -> should be closed & removed from DB.
    stale_order = await svc.create_order(
        TrackedOrderCreate(item_id="T4_RUNE", location_id="3008", auction_type="request", my_price=500)
    )
    await tracking.upsert_alert(tracked_id=stale_order.id, chat_id=111, message_id=801, now=now)

    # Order 2: outbid in DB with fresh competitor, missing card in non-paused chat 111 (chat 222 is paused).
    outbid_order = await svc.create_order(
        TrackedOrderCreate(item_id="T5_RUNE", location_id="3008", auction_type="request", my_price=1000)
    )
    await market_repo.upsert_orders(
        [
            NormalizedMarketOrder(
                order_id=8201,
                item_id="T5_RUNE",
                location_id="3008",
                quality=1,
                auction_type="request",
                unit_price=1100,
                amount=4,
                expires_at=now + timedelta(days=5),
                source="aodp_nats",
            )
        ],
        now=now,
    )
    await tracking.mark_outbid_notified(
        tracked_id=outbid_order.id,
        competitor_order_id=8201,
        competitor_price=1100,
        competitor_amount=4,
        notified_at=now,
        expected_my_price=1000,
        auction_type="request",
        best_price=1100,
    )
    await tracking.set_chat_paused(chat_id=222, is_paused=True, now=now)

    bot = _StubBot()
    sender = ThrottledTelegramSender(bot, min_interval_seconds=0.0, per_chat_min_interval_seconds=0.0)
    notifier = TgNotifierService(
        session_factory=session_factory,  # type: ignore[arg-type]
        sender=sender,
        allowed_chat_ids=[111, 222],
    )
    closed, sent = await notifier.reconcile_alerts()
    assert closed == 1
    assert sent == 1
    assert (111, 801) in bot.deleted
    assert await tracking.get_alerts_for_order(stale_order.id) == []
    outbid_alerts = await tracking.get_alerts_for_order(outbid_order.id)
    assert [a.chat_id for a in outbid_alerts] == [111]  # paused chat 222 skipped

    # Out-of-order stale resolved event (resolved_at < last_notified_at) MUST NOT close live card or drop newer pending event.
    newer_ts = now + timedelta(seconds=10)
    newer_evt = OutbidAlertEvent(
        tracked_order_id=outbid_order.id,
        item_id="T5_RUNE",
        location_id="3008",
        quality=1,
        auction_type="request",
        my_price=1000,
        competitor_price=1100,
        competitor_amount=4,
        competitor_order_id=8201,
        diff=100,
        outbid_count=1,
        total_competitors_count=1,
        total_competitors_amount=4,
        competitors=[CompetingOrderSummary(order_id=8201, unit_price=1100, amount=4, quality=1, diff=100)],
        source="aodp_nats",
        detected_at=newer_ts,
    )
    notifier._pending_events[outbid_order.id] = (1000, 1, newer_ts, newer_evt.model_dump_json().encode("utf-8"))
    stale_resolved = TrackedResolvedEvent(
        tracked_order_id=outbid_order.id,
        reason="repriced",
        new_price=1000,
        resolved_at=now - timedelta(seconds=5),
    )
    assert await notifier.handle_resolved_event_bytes(stale_resolved.model_dump_json().encode("utf-8")) == 0
    assert outbid_order.id in notifier._pending_events
    assert [a.chat_id for a in await tracking.get_alerts_for_order(outbid_order.id)] == [111]


async def test_ignored_sync_paused_cascade_reactivation_and_unig_guards(
    db_session: AsyncSession, fake_event_bus: FakeEventBus
) -> None:
    @asynccontextmanager
    async def session_factory() -> Any:
        yield db_session

    now = datetime.now(UTC)
    tracking = TrackingRepository(db_session)
    svc = TrackedOrderService(tracking, fake_event_bus)

    # Paused order + active order in Martlock (3008), plus active order in Bridgewatch (2004).
    o_paused = await svc.create_order(
        TrackedOrderCreate(item_id="T4_SOUL", location_id="3008", auction_type="request", my_price=500)
    )
    await svc.update_order(o_paused.id, TrackedOrderUpdate(status="paused"), now=now)
    o_bw = await svc.create_order(
        TrackedOrderCreate(item_id="T4_SOUL", location_id="2004", auction_type="request", my_price=500)
    )
    o_done = await svc.create_order(
        TrackedOrderCreate(item_id="T4_SOUL", location_id="1002", auction_type="request", my_price=500)
    )
    await svc.update_order(o_done.id, TrackedOrderUpdate(status="done"), now=now)

    # Adding global ignore transitions paused -> ignored as well.
    _, resolved = await svc.add_ignored_item(IgnoredItemCreate(item_id="T4_SOUL", location_id=""), now=now)
    assert {e.tracked_order_id for e in resolved} == {o_paused.id, o_bw.id}
    assert (await tracking.get_by_id(o_paused.id)).status == "ignored"  # type: ignore[union-attr]
    assert (await tracking.get_by_id(o_bw.id)).status == "ignored"  # type: ignore[union-attr]

    # Add city-specific rule for 2004 too, then remove global rule:
    # 3008 MUST reactivate to active, while 2004 stays ignored (covered by city rule)!
    await tracking.add_ignored_item(item_id="T4_SOUL", location_id="2004", now=now)
    reactivated = await svc.remove_ignored_item(item_id="T4_SOUL", location_id="", now=now)
    assert reactivated == 1
    assert (await tracking.get_by_id(o_paused.id)).status == "active"  # type: ignore[union-attr]
    assert (await tracking.get_by_id(o_bw.id)).status == "ignored"  # type: ignore[union-attr]
    assert (await tracking.get_by_id(o_done.id)).status == "done"  # type: ignore[union-attr]

    # Bot actions: unig on o_bw warns (still in /ignored), unig on o_done MUST NOT resurrect done!
    dp = build_dispatcher(
        session_factory=session_factory,  # type: ignore[arg-type]
        event_bus=fake_event_bus,
        allowed_chat_ids=[111],
    )
    bot = _StubBot()
    await dp.feed_update(bot, _cb_update(1, 111, OrderItemCB(action="unig", tid=o_bw.id.hex).pack(), now))  # type: ignore[arg-type]
    assert any("/ignored" in txt and is_alert for txt, is_alert in bot.answers)

    bot.answers.clear()
    await dp.feed_update(bot, _cb_update(2, 111, OrderItemCB(action="unig", tid=o_done.id.hex).pack(), now))  # type: ignore[arg-type]
    assert (await tracking.get_by_id(o_done.id)).status == "done"  # type: ignore[union-attr]
    assert any("нельзя" in txt.lower() and is_alert for txt, is_alert in bot.answers)

    # Removing city rule via /ignored UI reactivates remaining order & emits albion.tracked.changed.
    from app.workers.tg.callbacks import IgnoredCB

    fake_event_bus.published.clear()
    await tracking.update_order(
        (await tracking.get_by_id(o_bw.id)),  # type: ignore[arg-type]
        TrackedOrderUpdate(status="ignored"),
        now=now,
    )
    await dp.feed_update(bot, _msg_update(3, 111, "/ignored", now))  # type: ignore[arg-type]
    ig_msg_id = bot.sent[-1][1]
    await dp.feed_update(
        bot,
        _cb_update(4, 111, IgnoredCB(action="rm", idx=0).pack(), now, message_id=ig_msg_id),  # type: ignore[arg-type]
    )
    assert (await tracking.get_by_id(o_bw.id)).status == "active"  # type: ignore[union-attr]
    assert any(subj == SUBJECT_TRACKED_CHANGED for subj, _ in fake_event_bus.published)


async def test_bot_fsm_isolation_multi_book_inaccessible_rc_and_city_sort(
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
            CatalogItemRecord(
                unique_name="T4_SOUL",
                albion_index=12,
                name_en="Adept Soul",
                name_ru="Душа адепта",
                tier=4,
                enchant=0,
                category="token",
            ),
            CatalogItemRecord(
                unique_name="T5_SOUL",
                albion_index=13,
                name_en="Expert Soul",
                name_ru="Душа эксперта",
                tier=5,
                enchant=0,
                category="token",
            ),
        ]
    )
    # Q1 exists in Martlock (3008), while Caerleon (3005) only has Q3 -> per-city fallback must annotate [все кач.].
    await market_repo.upsert_orders(
        [
            NormalizedMarketOrder(
                order_id=9101,
                item_id="T4_RUNE",
                location_id="3008",
                quality=1,
                auction_type="request",
                unit_price=100,
                amount=1,
                expires_at=now + timedelta(days=5),
                source="aodp_nats",
            ),
            NormalizedMarketOrder(
                order_id=9102,
                item_id="T4_RUNE",
                location_id="3005",
                quality=3,
                auction_type="request",
                unit_price=222,
                amount=1,
                expires_at=now + timedelta(days=5),
                source="aodp_nats",
            ),
        ],
        now=now - timedelta(minutes=7),
    )

    dp = build_dispatcher(
        session_factory=session_factory,  # type: ignore[arg-type]
        event_bus=fake_event_bus,
        allowed_chat_ids=[111],
    )
    bot = _StubBot()

    # 1. Two /book pickers keep independent candidate lists keyed by message_id.
    await dp.feed_update(bot, _msg_update(10, 111, "/book руна", now))  # type: ignore[arg-type]
    picker_rune_id = bot.sent[-1][1]
    await dp.feed_update(bot, _msg_update(11, 111, "/book душа", now))  # type: ignore[arg-type]
    picker_soul_id = bot.sent[-1][1]

    # /orders clears active input state WITHOUT wiping book picker lists.
    order = await svc.create_order(
        TrackedOrderCreate(item_id="T4_RUNE", location_id="3008", auction_type="request", my_price=100)
    )
    await dp.feed_update(
        bot,
        _cb_update(12, 111, AlertActionCB(action="rc", tid=order.id.hex, price=0).pack(), now, inaccessible=True),  # type: ignore[arg-type]
    )
    # InaccessibleMessage (>48h) still sent the prompt via bot.send_message!
    assert any("Введи новую цену" in txt for _, _, txt in bot.sent)

    # /orders exits RepriceState.waiting_price so subsequent text is ignored AND preserves book_candidates_by_msg.
    await dp.feed_update(bot, _msg_update(13, 111, "/orders", now))  # type: ignore[arg-type]
    await dp.feed_update(bot, _msg_update(14, 111, "99999", now))  # type: ignore[arg-type]
    assert (await tracking.get_by_id(order.id)).my_price == 100  # type: ignore[union-attr]

    # Clicking picker 1 (руна) selects T4_RUNE (with [все кач.] in Caerleon and 7м назад age)!
    await dp.feed_update(bot, _cb_update(15, 111, BookCB(idx=0).pack(), now, message_id=picker_rune_id))  # type: ignore[arg-type]
    assert "T4_RUNE" in bot.edited[-1][2]
    assert "Caerleon [все кач.]" in bot.edited[-1][2]
    assert "7м назад" in bot.edited[-1][2]

    # Clicking picker 2 (душа) selects T4_SOUL, NOT overwritten by picker 1!
    await dp.feed_update(bot, _cb_update(16, 111, BookCB(idx=0).pack(), now, message_id=picker_soul_id))  # type: ignore[arg-type]
    assert "T4_SOUL" in bot.edited[-1][2]

    # Evicting picker 1 after >10 additional /book commands returns "Список устарел" instead of wrong item!
    for i in range(11):
        await dp.feed_update(bot, _msg_update(100 + i, 111, "/book руна", now))  # type: ignore[arg-type]
    bot.answers.clear()
    await dp.feed_update(bot, _cb_update(120, 111, BookCB(idx=0).pack(), now, message_id=picker_rune_id))  # type: ignore[arg-type]
    assert any("устарел" in txt.lower() and is_alert for txt, is_alert in bot.answers)

    # 2. City order list sorts outbid -> active -> paused -> ignored.
    o_ig = await svc.create_order(
        TrackedOrderCreate(item_id="T5_RUNE", location_id="2004", auction_type="request", my_price=100)
    )
    await svc.update_order(o_ig.id, TrackedOrderUpdate(status="ignored"), now=now)
    o_pa = await svc.create_order(
        TrackedOrderCreate(item_id="T5_RUNE", location_id="2004", auction_type="request", my_price=200)
    )
    await svc.update_order(o_pa.id, TrackedOrderUpdate(status="paused"), now=now)
    o_ac = await svc.create_order(
        TrackedOrderCreate(item_id="T5_RUNE", location_id="2004", auction_type="request", my_price=300)
    )
    o_ob = await svc.create_order(
        TrackedOrderCreate(item_id="T5_RUNE", location_id="2004", auction_type="request", my_price=400)
    )
    await tracking.mark_outbid_notified(
        tracked_id=o_ob.id,
        competitor_order_id=9201,
        competitor_price=450,
        competitor_amount=1,
        notified_at=now,
        expected_my_price=400,
        auction_type="request",
    )
    # Use AsyncMock(spec=Bot) just to verify no crash when rendering list.
    mock_bot = AsyncMock(spec=Bot)
    await dp.feed_update(mock_bot, _cb_update(17, 111, OrdersNavCB(view="city", loc="2004", page=0).pack(), now))
    # Verify exact status order rendered in stub bot too.
    await dp.feed_update(bot, _cb_update(18, 111, OrdersNavCB(view="city", loc="2004", page=0).pack(), now))  # type: ignore[arg-type]
    city_text = bot.edited[-1][2]
    assert city_text.index("400") < city_text.index("300") < city_text.index("200") < city_text.index("100")
    assert o_ac.id != o_ob.id
