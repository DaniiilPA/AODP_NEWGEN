"""Stage 5.7 regression tests for auto-clearing outbid alerts when competitors vanish."""

from __future__ import annotations

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from freezegun import freeze_time
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies import get_event_bus
from app.core.config import settings
from app.core.normalization import NormalizedMarketOrder
from app.db.models.market import MarketOrder
from app.db.models.tracking import TrackedOrder, TrackedOrderAlert, TrackedOrderCompetitor
from app.db.session import get_db_session
from app.main import create_app
from app.repositories.catalog_repo import CatalogRepository
from app.repositories.market_repo import MarketRepository
from app.repositories.tracking_repo import TrackingRepository
from app.schemas.aodp import RawMarketOrderPayload
from app.schemas.events import (
    SUBJECT_ORDER_UPSERTED,
    SUBJECT_TRACKED_CHANGED,
    SUBJECT_TRACKED_RESOLVED,
    TrackedChangedEvent,
    TrackedResolvedEvent,
)
from app.schemas.tracking import TrackedOrderCreate
from app.services.ingest_service import IngestService
from app.services.order_watcher_service import TrackedOrderService
from app.workers.tg.sender import ThrottledTelegramSender
from app.workers.tg_notifier import TgNotifierService
from tests.conftest import FakeEventBus

pytestmark = pytest.mark.integration


class _DeleteStubBot:
    def __init__(self) -> None:
        self.deleted: list[tuple[int, int]] = []
        self.edited: list[tuple[int, int, str]] = []

    async def delete_message(self, *, chat_id: int, message_id: int) -> bool:
        self.deleted.append((chat_id, message_id))
        return True

    async def edit_message_text(
        self, text: str, *, chat_id: int, message_id: int, parse_mode: str | None = None, reply_markup: Any = None
    ) -> Any:
        self.edited.append((chat_id, message_id, text))
        return True

    async def send_message(
        self, chat_id: int, text: str, *, parse_mode: str | None = None, reply_markup: Any = None
    ) -> Any:
        return SimpleNamespace(message_id=999)


async def _make_client(db_session: AsyncSession, fake_event_bus: FakeEventBus) -> httpx.AsyncClient:
    app = create_app(event_bus=fake_event_bus)

    async def _override_session() -> AsyncGenerator[AsyncSession, None]:
        yield db_session

    app.dependency_overrides[get_db_session] = _override_session
    app.dependency_overrides[get_event_bus] = lambda: fake_event_bus
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


def _raw_http_order(
    *,
    order_id: int,
    item_id: str,
    location_id: str,
    quality: int,
    auction_type: str,
    price_silver: int,
    amount: int,
    expires: str,
) -> dict[str, Any]:
    return {
        "Id": order_id,
        "ItemTypeId": item_id,
        "LocationId": location_id,
        "QualityLevel": quality,
        "UnitPriceSilver": price_silver * 10_000,
        "Amount": amount,
        "AuctionType": auction_type,
        "Expires": expires,
    }


def _session_factory(db_session: AsyncSession) -> Any:
    @asynccontextmanager
    async def _factory() -> AsyncGenerator[AsyncSession, None]:
        yield db_session

    return _factory


async def test_e2e_buy_competitor_pruned_resets_outbid_and_deletes_tg_cards(
    db_session: AsyncSession, fake_event_bus: FakeEventBus
) -> None:
    now = datetime(2026, 12, 24, 20, 0, tzinfo=UTC)
    exp = now + timedelta(days=10)
    tracking = TrackingRepository(db_session)
    market_repo = MarketRepository(db_session)
    bot = _DeleteStubBot()
    notifier = TgNotifierService(
        session_factory=_session_factory(db_session),
        sender=ThrottledTelegramSender(
            bot,  # type: ignore[arg-type]
            min_interval_seconds=0.0,
            per_chat_min_interval_seconds=0.0,
        ),
        allowed_chat_ids=[111, 222],
    )
    await fake_event_bus.subscribe(SUBJECT_TRACKED_RESOLVED, notifier.handle_resolved_event_bytes)

    tracked = await tracking.create(
        TrackedOrderCreate(
            item_id="T6_RUNE",
            location_id="1002",
            quality=1,
            auction_type="request",
            my_price=117,
            my_amount=50,
            my_order_id=90001,
            character_name="rapiraprime",
        ),
        location_id="1002",
    )
    new_count = await tracking.mark_outbid_notified(
        tracked_id=tracked.id,
        competitor_order_id=90002,
        competitor_price=140,
        competitor_amount=5,
        notified_at=now - timedelta(minutes=2),
        auction_type="request",
    )
    assert new_count == 1
    await tracking.upsert_alert(tracked_id=tracked.id, chat_id=111, message_id=501, now=now - timedelta(minutes=2))
    await tracking.upsert_alert(tracked_id=tracked.id, chat_id=222, message_id=502, now=now - timedelta(minutes=2))

    # Competitor 90002 is >15s old so a fresh my_client scan without it prunes it.
    await market_repo.upsert_orders(
        [
            NormalizedMarketOrder(
                order_id=90002,
                item_id="T6_RUNE",
                location_id="1002",
                quality=1,
                auction_type="request",
                unit_price=140,
                amount=5,
                expires_at=exp,
                source="my_client",
            )
        ],
        now=now - timedelta(minutes=2),
    )

    payload = {
        "Orders": [
            _raw_http_order(
                order_id=90001,
                item_id="T6_RUNE",
                location_id="1002",
                quality=1,
                auction_type="request",
                price_silver=117,
                amount=50,
                expires=exp.replace(tzinfo=None).isoformat(),
            )
        ]
    }
    secret = next(iter(settings.resolved_ingest_secrets().values()))
    with freeze_time("2026-12-24T20:00:00Z"):
        async with await _make_client(db_session, fake_event_bus) as client:
            resp = await client.post(f"/{secret}/marketorders.ingest", json=payload)
            assert resp.status_code == 200

    assert await db_session.get(MarketOrder, 90002) is None

    reloaded = await db_session.get(TrackedOrder, tracked.id)
    assert reloaded is not None
    assert reloaded.status == "active"
    assert reloaded.outbid_count == 0
    assert reloaded.last_notified_price is None
    assert reloaded.last_notified_at is None

    comps = (
        (
            await db_session.execute(
                select(TrackedOrderCompetitor).where(TrackedOrderCompetitor.tracked_order_id == tracked.id)
            )
        )
        .scalars()
        .all()
    )
    assert comps == []

    subjects = [subj for subj, _ in fake_event_bus.published]
    assert subjects == [SUBJECT_TRACKED_RESOLVED, SUBJECT_TRACKED_CHANGED, SUBJECT_ORDER_UPSERTED]

    resolved_event = fake_event_bus.published[0][1]
    assert isinstance(resolved_event, TrackedResolvedEvent)
    assert resolved_event.tracked_order_id == tracked.id
    assert resolved_event.reason == "competitor_gone"
    assert resolved_event.new_price is None

    changed_event = fake_event_bus.published[1][1]
    assert isinstance(changed_event, TrackedChangedEvent)
    assert changed_event.reason == "competitors_cleared"

    assert sorted(bot.deleted) == [(111, 501), (222, 502)]
    remaining_alerts = (
        (await db_session.execute(select(TrackedOrderAlert).where(TrackedOrderAlert.tracked_order_id == tracked.id)))
        .scalars()
        .all()
    )
    assert remaining_alerts == []


async def test_already_pruned_competitor_still_clears_outbid(
    db_session: AsyncSession, fake_event_bus: FakeEventBus
) -> None:
    now = datetime(2026, 12, 24, 20, 0, tzinfo=UTC)
    exp = now + timedelta(days=10)
    tracking = TrackingRepository(db_session)
    market_repo = MarketRepository(db_session)
    ingest = IngestService(market_repo, CatalogRepository(db_session), fake_event_bus)
    tracked_service = TrackedOrderService(tracking, fake_event_bus, market_repo=market_repo)

    tracked = await tracking.create(
        TrackedOrderCreate(
            item_id="T6_RUNE",
            location_id="1002",
            quality=1,
            auction_type="request",
            my_price=117,
            my_amount=20,
            my_order_id=91001,
        ),
        location_id="1002",
    )
    await tracking.mark_outbid_notified(
        tracked_id=tracked.id,
        competitor_order_id=91002,
        competitor_price=140,
        competitor_amount=3,
        notified_at=now - timedelta(minutes=5),
        auction_type="request",
    )
    # Market table already has no row for 91002, so prune_vanished_orders deletes 0 rows.
    scan = RawMarketOrderPayload(
        Id=91001,
        ItemTypeId="T6_RUNE",
        LocationId="1002",
        QualityLevel=1,
        UnitPriceSilver=117 * 10_000,
        Amount=20,
        AuctionType="request",
        Expires=exp.replace(tzinfo=None).isoformat(),
    )
    stats, _ = await ingest.ingest_orders([scan], source="my_client", now=now)
    assert stats.verified_scope is not None
    assert stats.verified_scope.pruned_count == 0

    resolved = await tracked_service.resolve_cleared_outbids(
        item_id=stats.verified_scope.item_id,
        location_id=stats.verified_scope.location_id,
        auction_type=stats.verified_scope.auction_type,
        observed_qualities=stats.verified_scope.observed_qualities,
        now=now,
    )
    assert len(resolved) == 1
    assert resolved[0].tracked_order_id == tracked.id
    assert resolved[0].reason == "competitor_gone"

    reloaded = await db_session.get(TrackedOrder, tracked.id)
    assert reloaded is not None
    assert reloaded.status == "active"
    assert reloaded.outbid_count == 0


async def test_partial_clearance_keeps_outbid_when_another_competitor_remains(
    db_session: AsyncSession, fake_event_bus: FakeEventBus
) -> None:
    now = datetime(2026, 12, 24, 20, 0, tzinfo=UTC)
    exp = now + timedelta(days=10)
    tracking = TrackingRepository(db_session)
    market_repo = MarketRepository(db_session)
    ingest = IngestService(market_repo, CatalogRepository(db_session), fake_event_bus)
    tracked_service = TrackedOrderService(tracking, fake_event_bus, market_repo=market_repo)

    tracked = await tracking.create(
        TrackedOrderCreate(
            item_id="T6_RUNE",
            location_id="1002",
            quality=1,
            auction_type="request",
            my_price=117,
            my_amount=20,
            my_order_id=92001,
        ),
        location_id="1002",
    )
    await tracking.mark_outbid_notified(
        tracked_id=tracked.id,
        competitor_order_id=92002,
        competitor_price=140,
        competitor_amount=3,
        notified_at=now - timedelta(minutes=2),
        auction_type="request",
        extra_competitors=[(92003, 125, 2)],
    )
    await market_repo.upsert_orders(
        [
            NormalizedMarketOrder(
                order_id=92002,
                item_id="T6_RUNE",
                location_id="1002",
                quality=1,
                auction_type="request",
                unit_price=140,
                amount=3,
                expires_at=exp,
                source="my_client",
            ),
            NormalizedMarketOrder(
                order_id=92003,
                item_id="T6_RUNE",
                location_id="1002",
                quality=1,
                auction_type="request",
                unit_price=125,
                amount=2,
                expires_at=exp,
                source="my_client",
            ),
        ],
        now=now - timedelta(minutes=2),
    )

    # 92002 vanished, but 92003 at 125 still beats my_price=117.
    scan = [
        RawMarketOrderPayload(
            Id=92003,
            ItemTypeId="T6_RUNE",
            LocationId="1002",
            QualityLevel=1,
            UnitPriceSilver=125 * 10_000,
            Amount=2,
            AuctionType="request",
            Expires=exp.replace(tzinfo=None).isoformat(),
        ),
        RawMarketOrderPayload(
            Id=92001,
            ItemTypeId="T6_RUNE",
            LocationId="1002",
            QualityLevel=1,
            UnitPriceSilver=117 * 10_000,
            Amount=20,
            AuctionType="request",
            Expires=exp.replace(tzinfo=None).isoformat(),
        ),
    ]
    stats, _ = await ingest.ingest_orders(scan, source="my_client", now=now)
    assert stats.verified_scope is not None
    assert stats.verified_scope.pruned_count == 1

    resolved = await tracked_service.resolve_cleared_outbids(
        item_id=stats.verified_scope.item_id,
        location_id=stats.verified_scope.location_id,
        auction_type=stats.verified_scope.auction_type,
        observed_qualities=stats.verified_scope.observed_qualities,
        now=now,
    )
    assert resolved == []
    reloaded = await db_session.get(TrackedOrder, tracked.id)
    assert reloaded is not None
    assert reloaded.status == "outbid"


async def test_safety_guards_skip_page2_opposite_side_and_other_quality(
    db_session: AsyncSession, fake_event_bus: FakeEventBus
) -> None:
    now = datetime(2026, 12, 24, 20, 0, tzinfo=UTC)
    exp = now + timedelta(days=10)
    tracking = TrackingRepository(db_session)
    market_repo = MarketRepository(db_session)
    ingest = IngestService(market_repo, CatalogRepository(db_session), fake_event_bus)
    tracked_service = TrackedOrderService(tracking, fake_event_bus, market_repo=market_repo)

    tracked = await tracking.create(
        TrackedOrderCreate(
            item_id="T6_RUNE",
            location_id="1002",
            quality=1,
            auction_type="request",
            my_price=117,
            my_amount=20,
            my_order_id=93001,
        ),
        location_id="1002",
    )
    await tracking.mark_outbid_notified(
        tracked_id=tracked.id,
        competitor_order_id=93100,
        competitor_price=140,
        competitor_amount=1,
        notified_at=now - timedelta(minutes=1),
        auction_type="request",
    )

    # Seed 10 fresh my_client orders at prices > 120 so a scan at 117 looks like page 2.
    await market_repo.upsert_orders(
        [
            NormalizedMarketOrder(
                order_id=93100 + i,
                item_id="T6_RUNE",
                location_id="1002",
                quality=1,
                auction_type="request",
                unit_price=130 + i,
                amount=1,
                expires_at=exp,
                source="my_client",
            )
            for i in range(10)
        ],
        now=now - timedelta(minutes=1),
    )

    # Guard 1: page-2 scan returns verified_scope=None.
    page2_scan = RawMarketOrderPayload(
        Id=93001,
        ItemTypeId="T6_RUNE",
        LocationId="1002",
        QualityLevel=1,
        UnitPriceSilver=117 * 10_000,
        Amount=20,
        AuctionType="request",
        Expires=exp.replace(tzinfo=None).isoformat(),
    )
    stats_p2, _ = await ingest.ingest_orders([page2_scan], source="my_client", now=now)
    assert stats_p2.verified_scope is None

    # Guard 2: opposite side (offer) does not reset request order.
    offer_scan = RawMarketOrderPayload(
        Id=93200,
        ItemTypeId="T6_RUNE",
        LocationId="1002",
        QualityLevel=1,
        UnitPriceSilver=200 * 10_000,
        Amount=5,
        AuctionType="offer",
        Expires=exp.replace(tzinfo=None).isoformat(),
    )
    stats_offer, _ = await ingest.ingest_orders([offer_scan], source="my_client", now=now)
    assert stats_offer.verified_scope is not None
    assert (
        await tracked_service.resolve_cleared_outbids(
            item_id=stats_offer.verified_scope.item_id,
            location_id=stats_offer.verified_scope.location_id,
            auction_type=stats_offer.verified_scope.auction_type,
            observed_qualities=stats_offer.verified_scope.observed_qualities,
            now=now,
        )
        == []
    )

    # Guard 3: different quality (Q3) does not reset Q1 order.
    q3_scan = RawMarketOrderPayload(
        Id=93300,
        ItemTypeId="T6_RUNE",
        LocationId="1002",
        QualityLevel=3,
        UnitPriceSilver=100 * 10_000,
        Amount=5,
        AuctionType="request",
        Expires=exp.replace(tzinfo=None).isoformat(),
    )
    stats_q3, _ = await ingest.ingest_orders([q3_scan], source="my_client", now=now)
    assert stats_q3.verified_scope is not None
    assert (
        await tracked_service.resolve_cleared_outbids(
            item_id=stats_q3.verified_scope.item_id,
            location_id=stats_q3.verified_scope.location_id,
            auction_type=stats_q3.verified_scope.auction_type,
            observed_qualities=stats_q3.verified_scope.observed_qualities,
            now=now,
        )
        == []
    )

    reloaded = await db_session.get(TrackedOrder, tracked.id)
    assert reloaded is not None
    assert reloaded.status == "outbid"


async def test_sell_competitor_pruned_resets_outbid(db_session: AsyncSession, fake_event_bus: FakeEventBus) -> None:
    now = datetime(2026, 12, 24, 20, 0, tzinfo=UTC)
    exp = now + timedelta(days=10)
    tracking = TrackingRepository(db_session)
    market_repo = MarketRepository(db_session)
    ingest = IngestService(market_repo, CatalogRepository(db_session), fake_event_bus)
    tracked_service = TrackedOrderService(tracking, fake_event_bus, market_repo=market_repo)

    tracked = await tracking.create(
        TrackedOrderCreate(
            item_id="T6_SWORD",
            location_id="3008",
            quality=2,
            auction_type="offer",
            my_price=50_000,
            my_amount=2,
            my_order_id=94001,
        ),
        location_id="3008",
    )
    await tracking.mark_outbid_notified(
        tracked_id=tracked.id,
        competitor_order_id=94002,
        competitor_price=49_999,
        competitor_amount=1,
        notified_at=now - timedelta(minutes=2),
        auction_type="offer",
    )
    await market_repo.upsert_orders(
        [
            NormalizedMarketOrder(
                order_id=94002,
                item_id="T6_SWORD",
                location_id="3008",
                quality=2,
                auction_type="offer",
                unit_price=49_999,
                amount=1,
                expires_at=exp,
                source="my_client",
            )
        ],
        now=now - timedelta(minutes=2),
    )

    scan = RawMarketOrderPayload(
        Id=94001,
        ItemTypeId="T6_SWORD",
        LocationId="3008",
        QualityLevel=2,
        UnitPriceSilver=50_000 * 10_000,
        Amount=2,
        AuctionType="offer",
        Expires=exp.replace(tzinfo=None).isoformat(),
    )
    stats, _ = await ingest.ingest_orders([scan], source="my_client", now=now)
    assert stats.verified_scope is not None
    assert stats.verified_scope.pruned_count == 1

    resolved = await tracked_service.resolve_cleared_outbids(
        item_id=stats.verified_scope.item_id,
        location_id=stats.verified_scope.location_id,
        auction_type=stats.verified_scope.auction_type,
        observed_qualities=stats.verified_scope.observed_qualities,
        now=now,
    )
    assert len(resolved) == 1
    assert resolved[0].tracked_order_id == tracked.id
    assert resolved[0].reason == "competitor_gone"

    reloaded = await db_session.get(TrackedOrder, tracked.id)
    assert reloaded is not None
    assert reloaded.status == "active"
    assert reloaded.outbid_count == 0
    assert reloaded.last_notified_price is None


async def test_cross_quality_competitor_and_empty_prune_guards(
    db_session: AsyncSession, fake_event_bus: FakeEventBus
) -> None:
    now = datetime(2026, 12, 24, 20, 0, tzinfo=UTC)
    exp = now + timedelta(days=10)
    tracking = TrackingRepository(db_session)
    market_repo = MarketRepository(db_session)
    ingest = IngestService(market_repo, CatalogRepository(db_session), fake_event_bus)
    tracked_service = TrackedOrderService(tracking, fake_event_bus, market_repo=market_repo)

    # Empty inputs to prune_vanished_orders must return trusted=False.
    empty_ids = await market_repo.prune_vanished_orders(
        item_id="T6_RUNE",
        location_id="1002",
        auction_type="request",
        keep_order_ids=[],
        observed_qualities=[1],
        stale_before=now - timedelta(seconds=15),
        now=now,
    )
    assert empty_ids.deleted == 0 and empty_ids.trusted is False

    empty_quals = await market_repo.prune_vanished_orders(
        item_id="T6_RUNE",
        location_id="1002",
        auction_type="request",
        keep_order_ids=[1],
        observed_qualities=[],
        stale_before=now - timedelta(seconds=15),
        now=now,
    )
    assert empty_quals.deleted == 0 and empty_quals.trusted is False

    # Q2 BUY order beaten by a live Q1 competitor must NOT clear on a Q2-only scan.
    buy_q2 = await tracking.create(
        TrackedOrderCreate(
            item_id="T6_SWORD",
            location_id="1002",
            quality=2,
            auction_type="request",
            my_price=10_000,
            my_amount=1,
            my_order_id=95001,
        ),
        location_id="1002",
    )
    await tracking.mark_outbid_notified(
        tracked_id=buy_q2.id,
        competitor_order_id=95002,
        competitor_price=10_500,
        competitor_amount=1,
        notified_at=now - timedelta(minutes=2),
        auction_type="request",
    )
    await market_repo.upsert_orders(
        [
            NormalizedMarketOrder(
                order_id=95002,
                item_id="T6_SWORD",
                location_id="1002",
                quality=1,
                auction_type="request",
                unit_price=10_500,
                amount=1,
                expires_at=exp,
                source="my_client",
            )
        ],
        now=now - timedelta(minutes=2),
    )

    # Q2 SELL order beaten by a live Q3 competitor must NOT clear on a Q2-only scan.
    sell_q2 = await tracking.create(
        TrackedOrderCreate(
            item_id="T6_SWORD",
            location_id="1002",
            quality=2,
            auction_type="offer",
            my_price=20_000,
            my_amount=1,
            my_order_id=95011,
        ),
        location_id="1002",
    )
    await tracking.mark_outbid_notified(
        tracked_id=sell_q2.id,
        competitor_order_id=95012,
        competitor_price=19_500,
        competitor_amount=1,
        notified_at=now - timedelta(minutes=2),
        auction_type="offer",
    )
    await market_repo.upsert_orders(
        [
            NormalizedMarketOrder(
                order_id=95012,
                item_id="T6_SWORD",
                location_id="1002",
                quality=3,
                auction_type="offer",
                unit_price=19_500,
                amount=1,
                expires_at=exp,
                source="my_client",
            )
        ],
        now=now - timedelta(minutes=2),
    )

    buy_scan = RawMarketOrderPayload(
        Id=95001,
        ItemTypeId="T6_SWORD",
        LocationId="1002",
        QualityLevel=2,
        UnitPriceSilver=10_000 * 10_000,
        Amount=1,
        AuctionType="request",
        Expires=exp.replace(tzinfo=None).isoformat(),
    )
    sell_scan = RawMarketOrderPayload(
        Id=95011,
        ItemTypeId="T6_SWORD",
        LocationId="1002",
        QualityLevel=2,
        UnitPriceSilver=20_000 * 10_000,
        Amount=1,
        AuctionType="offer",
        Expires=exp.replace(tzinfo=None).isoformat(),
    )
    stats_buy, _ = await ingest.ingest_orders([buy_scan], source="my_client", now=now)
    assert stats_buy.verified_scope is not None
    assert (
        await tracked_service.resolve_cleared_outbids(
            item_id=stats_buy.verified_scope.item_id,
            location_id=stats_buy.verified_scope.location_id,
            auction_type=stats_buy.verified_scope.auction_type,
            observed_qualities=stats_buy.verified_scope.observed_qualities,
            now=now,
        )
        == []
    )

    stats_sell, _ = await ingest.ingest_orders([sell_scan], source="my_client", now=now)
    assert stats_sell.verified_scope is not None
    assert (
        await tracked_service.resolve_cleared_outbids(
            item_id=stats_sell.verified_scope.item_id,
            location_id=stats_sell.verified_scope.location_id,
            auction_type=stats_sell.verified_scope.auction_type,
            observed_qualities=stats_sell.verified_scope.observed_qualities,
            now=now,
        )
        == []
    )

    buy_after = await db_session.get(TrackedOrder, buy_q2.id)
    sell_after = await db_session.get(TrackedOrder, sell_q2.id)
    assert buy_after is not None and buy_after.status == "outbid"
    assert sell_after is not None and sell_after.status == "outbid"


async def test_orders_menu_shows_all_active_orders_and_all_view_pagination(
    db_session: AsyncSession, fake_event_bus: FakeEventBus
) -> None:
    from aiogram.methods import AnswerCallbackQuery, EditMessageText, SendMessage
    from aiogram.types import CallbackQuery, Chat, Message, Update, User

    from app.schemas.tracking import TrackedOrderUpdate
    from app.workers.tg.callbacks import OrdersNavCB
    from app.workers.tg_notifier import build_dispatcher

    class _OrdersStubBot:
        id = 42

        def __init__(self) -> None:
            self._next_id = 300
            self.sent: list[tuple[int, str, Any]] = []
            self.edited: list[tuple[int, str, Any]] = []

        async def usernames(self) -> tuple[str, ...]:
            return ("MyBot",)

        async def __call__(self, method: Any, request_timeout: int | None = None) -> Any:
            if isinstance(method, SendMessage):
                self._next_id += 1
                self.sent.append((int(method.chat_id), method.text, method.reply_markup))
                return Message(
                    message_id=self._next_id,
                    date=datetime.now(UTC),
                    chat=Chat(id=int(method.chat_id), type="private"),
                    text=method.text,
                )
            if isinstance(method, EditMessageText):
                self.edited.append((int(method.chat_id or 0), method.text, method.reply_markup))
                return True
            if isinstance(method, AnswerCallbackQuery):
                return True
            raise AssertionError(f"Unexpected method: {type(method)!r}")

    now = datetime(2026, 12, 24, 20, 0, tzinfo=UTC)
    tracking = TrackingRepository(db_session)
    o_martlock_outbid = await tracking.create(
        TrackedOrderCreate(
            item_id="T6_RUNE",
            location_id="3008",
            quality=1,
            auction_type="request",
            my_price=111,
            my_amount=10,
            character_name="rapiraprime",
        ),
        location_id="3008",
    )
    await tracking.mark_outbid_notified(
        tracked_id=o_martlock_outbid.id,
        competitor_order_id=99001,
        competitor_price=120,
        competitor_amount=2,
        notified_at=now,
        auction_type="request",
    )
    await tracking.create(
        TrackedOrderCreate(
            item_id="T6_SOUL",
            location_id="3008",
            quality=1,
            auction_type="request",
            my_price=700,
            my_amount=5,
            character_name="rapiraprime",
        ),
        location_id="3008",
    )
    await tracking.create(
        TrackedOrderCreate(
            item_id="T6_RELIC",
            location_id="4002",
            quality=1,
            auction_type="offer",
            my_price=2600,
            my_amount=3,
            character_name="foodcourt",
        ),
        location_id="4002",
    )
    done_row = await tracking.create(
        TrackedOrderCreate(
            item_id="T4_RUNE",
            location_id="1002",
            quality=1,
            auction_type="request",
            my_price=4,
            my_amount=1,
        ),
        location_id="1002",
    )
    await tracking.update_order(done_row, TrackedOrderUpdate(status="done"), now=now)
    ig_row = await tracking.create(
        TrackedOrderCreate(
            item_id="T4_SOUL",
            location_id="1002",
            quality=1,
            auction_type="request",
            my_price=50,
            my_amount=1,
        ),
        location_id="1002",
    )
    await tracking.update_order(ig_row, TrackedOrderUpdate(status="ignored"), now=now)

    bot = _OrdersStubBot()
    dp = build_dispatcher(
        session_factory=_session_factory(db_session),
        event_bus=fake_event_bus,
        allowed_chat_ids=[111],
    )
    user = User(id=111, is_bot=False, first_name="Tester")
    chat = Chat(id=111, type="private")
    await dp.feed_update(
        bot,  # type: ignore[arg-type]
        Update(update_id=1, message=Message(message_id=1, date=now, chat=chat, from_user=user, text="/orders")),
    )
    assert len(bot.sent) == 1
    menu_text, menu_kb = bot.sent[0][1], bot.sent[0][2]
    assert "Active: 2 · 🔴 Outbid: 1 · 🚫 Ignored: 1" in menu_text
    assert "📍 Martlock" in menu_text
    assert "📍 Fort Sterling" in menu_text
    assert "T6_RUNE" in menu_text and "120" in menu_text
    assert "T6_SOUL" in menu_text
    assert "T6_RELIC" in menu_text
    assert "T4_RUNE" not in menu_text
    assert "T4_SOUL" not in menu_text

    btn_texts = [b.text for row in menu_kb.inline_keyboard for b in row]
    assert "🔴 Перебитые (1)" in btn_texts
    assert "📋 Все активные (3)" in btn_texts
    assert "Martlock (2)" in btn_texts
    assert "Fort Sterling (1)" in btn_texts

    cb_msg = Message(message_id=301, date=now, chat=chat, text="menu")
    cb = CallbackQuery(
        id="cb-all",
        from_user=user,
        chat_instance="ci",
        data=OrdersNavCB(view="all", loc="", page=0).pack(),
        message=cb_msg,
    )
    await dp.feed_update(bot, Update(update_id=2, callback_query=cb))  # type: ignore[arg-type]
    assert len(bot.edited) == 1
    all_text, all_kb = bot.edited[0][1], bot.edited[0][2]
    assert "📋 Все активные ордера (3)" in all_text
    assert "📍 Fort Sterling" in all_text and "📍 Martlock" in all_text
    assert "T4_RUNE" not in all_text and "T4_SOUL" not in all_text
    # 3 order picker buttons + 1 navigation row ("🏠 Города").
    assert len(all_kb.inline_keyboard) == 4
