from datetime import UTC, datetime, timedelta, timezone

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.catalog_parser import CatalogItemRecord
from app.core.exceptions import ConflictError, ValidationError
from app.core.normalization import NormalizedMarketHistory, NormalizedMarketOrder
from app.db.models.market import MarketHistory, MarketOrder
from app.repositories.catalog_repo import CatalogRepository
from app.repositories.market_repo import MarketRepository
from app.repositories.tracking_repo import TrackingRepository
from app.schemas.aodp import RawMarketHistoryEntry, RawMarketHistoryPayload, RawMarketOrderPayload
from app.schemas.events import OrderUpsertedEvent
from app.schemas.tracking import TrackedOrderCreate, TrackedOrderUpdate
from app.services.ingest_service import IngestService
from app.services.market_service import MarketService
from app.services.order_watcher_service import OrderWatcherService, TrackedOrderService
from tests.conftest import FakeEventBus

pytestmark = pytest.mark.integration


def _raw_order(
    order_id: int,
    *,
    item_id: str = "T5_RELIC",
    location_id: str = "3008",
    price: int = 10_000,
    amount: int = 10,
    auction_type: str = "request",
    quality: int = 1,
    expires: str = "2027-01-20T12:00:00",
) -> RawMarketOrderPayload:
    return RawMarketOrderPayload(
        Id=order_id,
        ItemTypeId=item_id,
        LocationId=location_id,
        QualityLevel=quality,
        UnitPriceSilver=price,
        Amount=amount,
        AuctionType=auction_type,  # type: ignore[arg-type]
        Expires=expires,
    )


async def test_freshness_filter_expired_drop_and_my_client_priority(
    db_session: AsyncSession, fake_event_bus: FakeEventBus
) -> None:
    now = datetime(2026, 12, 22, 12, 0, tzinfo=UTC)
    market_repo = MarketRepository(db_session)
    tracking_repo = TrackingRepository(db_session)
    ingest = IngestService(market_repo, CatalogRepository(db_session), fake_event_bus)
    tracked_svc = TrackedOrderService(tracking_repo, fake_event_bus)
    watcher = OrderWatcherService(fake_event_bus, competitor_freshness_minutes=30)

    # 1. Expired order is dropped at ingest time and never persisted.
    expired_raw = _raw_order(1001, expires=(now - timedelta(minutes=1)).isoformat())
    valid_raw = _raw_order(1002, price=9_500_0000, expires=(now + timedelta(days=5)).isoformat())
    stats, persisted = await ingest.ingest_orders([expired_raw, valid_raw], source="my_client", now=now)
    assert stats.received == 2
    assert stats.accepted == 1
    assert stats.skipped == 1
    assert [o.order_id for o in persisted] == [1002]
    assert await db_session.get(MarketOrder, 1001) is None

    # 2. Stale aodp_nats within priority window MUST NOT overwrite fresh my_client row.
    stale_nats = _raw_order(1002, price=9_000, expires=(now + timedelta(days=5)).isoformat())
    s_stale, p_stale = await ingest.ingest_orders(
        [stale_nats],
        source="aodp_nats",
        now=now + timedelta(minutes=2),
        my_client_priority_minutes=10,
    )
    assert s_stale.accepted == 0
    assert p_stale == []
    row = await db_session.get(MarketOrder, 1002)
    assert row is not None and row.unit_price == 9_500 and row.source == "my_client"

    # After priority window passes, aodp_nats MAY update the row.
    s_after, p_after = await ingest.ingest_orders(
        [stale_nats],
        source="aodp_nats",
        now=now + timedelta(minutes=15),
        my_client_priority_minutes=10,
    )
    assert s_after.accepted == 1 and len(p_after) == 1

    # 3. Dead 2-hour-old competitor is excluded from get_competing_orders() when freshness=30m.
    old_dead = NormalizedMarketOrder(
        order_id=1003,
        item_id="T5_RELIC",
        location_id="3008",
        quality=1,
        auction_type="request",
        unit_price=12_000,
        amount=5,
        expires_at=now + timedelta(days=10),
        source="aodp_nats",
    )
    fresh_comp = NormalizedMarketOrder(
        order_id=1004,
        item_id="T5_RELIC",
        location_id="3008",
        quality=1,
        auction_type="request",
        unit_price=9_600,
        amount=2,
        expires_at=now + timedelta(days=10),
        source="aodp_nats",
    )
    await market_repo.upsert_orders([old_dead], now=now - timedelta(hours=2))
    await market_repo.upsert_orders([fresh_comp], now=now - timedelta(minutes=2))

    await tracked_svc.create_order(
        TrackedOrderCreate(item_id="T5_RELIC", location_id="3008", auction_type="request", my_price=9_500)
    )
    await watcher.reload_cache(tracking_repo)

    # Expired OrderUpsertedEvent is ignored immediately.
    expired_evt = OrderUpsertedEvent(
        order_id=1005,
        item_id="T5_RELIC",
        location_id="3008",
        quality=1,
        auction_type="request",
        unit_price=11_000,
        amount=1,
        source="aodp_nats",
        observed_at=now,
        expires_at=now - timedelta(seconds=10),
    )
    exp_alerts, exp_pend = await watcher.handle_order_upserted(
        expired_evt, repo=tracking_repo, market_repo=market_repo, now=now
    )
    assert exp_alerts == [] and exp_pend is None

    # Live event sees ONLY fresh_comp (9600), NOT old_dead (12000).
    live_evt = expired_evt.model_copy(
        update={"order_id": 1004, "unit_price": 9_600, "expires_at": now + timedelta(days=10)}
    )
    alerts, pend = await watcher.handle_order_upserted(live_evt, repo=tracking_repo, market_repo=market_repo, now=now)
    assert len(alerts) == 1
    assert alerts[0].competitor_price == 9_600
    assert alerts[0].competitors[0].updated_at is not None
    watcher.apply_cache_update(pend)


async def test_history_upsert_no_regression(db_session: AsyncSession) -> None:
    repo = MarketRepository(db_session)
    ts = datetime(2026, 12, 22, 10, 0, tzinfo=UTC)
    fresh = NormalizedMarketHistory(
        item_id="T4_RUNE",
        location_id="0007",
        quality=1,
        timescale=0,
        bucket_timestamp=ts,
        item_count=20,
        avg_price=100,
        source="my_client",
    )
    stale = NormalizedMarketHistory(
        item_id="T4_RUNE",
        location_id="0007",
        quality=1,
        timescale=0,
        bucket_timestamp=ts,
        item_count=5,
        avg_price=90,
        source="aodp_nats",
    )
    await repo.upsert_histories([fresh])
    await repo.upsert_histories([stale])
    row = await db_session.get(MarketHistory, ("T4_RUNE", "0007", 1, 0, ts))
    assert row is not None and row.item_count == 20 and row.avg_price == 100


async def test_optimistic_lock_greatest_price_eviction_and_pause_resolved(
    db_session: AsyncSession, fake_event_bus: FakeEventBus
) -> None:
    now = datetime(2026, 12, 22, 12, 0, tzinfo=UTC)
    repo = TrackingRepository(db_session)
    svc = TrackedOrderService(repo, fake_event_bus)
    watcher = OrderWatcherService(fake_event_bus)

    order = await svc.create_order(
        TrackedOrderCreate(item_id="T6_SOUL", location_id="1002", auction_type="request", my_price=1000)
    )
    await watcher.reload_cache(repo)

    # First competitor 1050, second lower competitor 1020 -> last_notified_price MUST stay 1050.
    e1 = OrderUpsertedEvent(
        order_id=2001,
        item_id="T6_SOUL",
        location_id="1002",
        quality=1,
        auction_type="request",
        unit_price=1050,
        amount=1,
        source="aodp_nats",
        observed_at=now,
    )
    a1, p1 = await watcher.handle_order_upserted(e1, repo=repo, now=now)
    assert len(a1) == 1
    watcher.apply_cache_update(p1)

    e2 = e1.model_copy(update={"order_id": 2002, "unit_price": 1020})
    a2, p2 = await watcher.handle_order_upserted(e2, repo=repo, now=now)
    assert len(a2) == 1
    watcher.apply_cache_update(p2)

    db_row = await repo.get_by_id(order.id)
    assert db_row is not None and db_row.last_notified_price == 1050 and db_row.outbid_count == 2

    # PATCH from outbid -> paused without price change MUST emit TrackedResolvedEvent.
    _, resolved = await svc.update_order(order.id, TrackedOrderUpdate(status="paused"), now=now)
    assert resolved is not None and resolved.reason == "closed"

    # Reactivate and reprice to 1100 WITHOUT reloading watcher cache (simulates race).
    await svc.update_order(order.id, TrackedOrderUpdate(my_price=1100, status="active"), now=now)
    stale_evt = e1.model_copy(update={"order_id": 2003, "unit_price": 1080})
    a_stale, p_stale = await watcher.handle_order_upserted(stale_evt, repo=repo, now=now)
    assert a_stale == []
    # Cache MUST be marked dirty so stale entry is evicted!
    assert p_stale is not None
    watcher.apply_cache_update(p_stale)
    assert watcher.cached_count == 0

    after = await repo.get_by_id(order.id)
    assert after is not None and after.status == "active" and after.my_price == 1100


async def test_sync_my_orders_safety_manual_adoption_and_closed_cleanup(
    db_session: AsyncSession, fake_event_bus: FakeEventBus
) -> None:
    now = datetime(2026, 12, 22, 12, 0, tzinfo=UTC)
    tracking_repo = TrackingRepository(db_session)
    market_repo = MarketRepository(db_session)
    svc = TrackedOrderService(tracking_repo, fake_event_bus)

    # 1. Manual order without my_order_id gets adopted instead of duplicated.
    manual = await svc.create_order(
        TrackedOrderCreate(
            item_id="T4_RUNE", location_id="0007", quality=1, auction_type="request", my_price=500, character_name="P1"
        )
    )
    res_adopt, _ = await svc.sync_my_orders(
        auction_type="request",
        character_name="P1",
        location_id="0007",
        is_full_snapshot=True,
        raw_orders=[_raw_order(3001, item_id="T4_RUNE", location_id="0007", price=5_000_000)],
        now=now,
    )
    assert res_adopt.synced == 1 and res_adopt.snapshot_applied is True
    all_t4 = await tracking_repo.list_orders(location_id="0007")
    assert len(all_t4) == 1
    assert all_t4[0].id == manual.id and all_t4[0].my_order_id == 3001 and all_t4[0].origin == "auto_sync"

    # 2. Seed two auto_sync orders (one active in market_orders, one ignored).
    await svc.sync_my_orders(
        auction_type="request",
        character_name="P1",
        location_id="3008",
        is_full_snapshot=True,
        raw_orders=[
            _raw_order(3010, item_id="T5_SOUL", location_id="3008", price=8_000_000),
            _raw_order(3011, item_id="T5_RUNE", location_id="3008", price=3_000_000),
        ],
        now=now,
    )
    r3011 = await tracking_repo.get_by_my_order_id(3011)
    assert r3011 is not None
    await svc.update_order(r3011.id, TrackedOrderUpdate(status="ignored"), now=now)
    await market_repo.upsert_orders(
        [
            NormalizedMarketOrder(
                order_id=3010,
                item_id="T5_SOUL",
                location_id="3008",
                quality=1,
                auction_type="request",
                unit_price=800,
                amount=10,
                expires_at=now + timedelta(days=5),
                source="aodp_nats",
            )
        ],
        now=now,
    )

    # 3. Partial parse failure (skipped > 0) MUST NOT close existing orders.
    res_partial, ev_partial = await svc.sync_my_orders(
        auction_type="request",
        character_name="P1",
        location_id="3008",
        is_full_snapshot=True,
        raw_orders=[_raw_order(3099, item_id="T5_SOUL", location_id="1002", price=8_000_000)],  # wrong city!
        now=now + timedelta(minutes=1),
    )
    assert res_partial.skipped == 1 and res_partial.closed == 0 and res_partial.snapshot_applied is False
    assert ev_partial == []

    # 4. Clean empty full snapshot closes active AND retires ignored; removes 3010 from market_orders;
    #    3010 stays in own_order_ids during ORDER_TTL_HOURS.
    res_empty, ev_empty = await svc.sync_my_orders(
        auction_type="request",
        character_name="P1",
        location_id="3008",
        is_full_snapshot=True,
        raw_orders=[],
        now=now + timedelta(minutes=2),
    )
    assert res_empty.closed == 1 and res_empty.snapshot_applied is True
    assert len(ev_empty) == 1
    assert await db_session.get(MarketOrder, 3010) is None
    r3011_after = await tracking_repo.get_by_my_order_id(3011)
    assert r3011_after is not None and r3011_after.status == "done"
    own_ids = await tracking_repo.list_all_own_order_ids(recent_done_hours=48, now=now + timedelta(minutes=2))
    assert 3010 in own_ids and 3011 in own_ids

    # 5. Duplicate my_order_id raises ConflictError (via repo IntegrityError guard too).
    with pytest.raises(ConflictError):
        await tracking_repo.create(
            TrackedOrderCreate(
                item_id="T4_RUNE", location_id="0007", auction_type="request", my_price=500, my_order_id=3001
            ),
            location_id="0007",
        )

    # 6. Manual order of Alt1 is NOT hijacked by Alt2's myorders.ingest with the same item/city/price.
    p1_manual = await svc.create_order(
        TrackedOrderCreate(
            item_id="T7_RUNE", location_id="0007", quality=1, auction_type="request", my_price=900, character_name="P1"
        )
    )
    await svc.sync_my_orders(
        auction_type="request",
        character_name="P2",
        location_id="0007",
        is_full_snapshot=False,
        raw_orders=[_raw_order(3050, item_id="T7_RUNE", location_id="0007", price=9_000_000)],
        now=now + timedelta(minutes=3),
    )
    p1_check = await tracking_repo.get_by_id(p1_manual.id)
    assert p1_check is not None and p1_check.my_order_id is None and p1_check.character_name == "P1"

    # 7. Syncing a teammate order purges it from tracked_order_competitors if mistakenly recorded earlier.
    await tracking_repo.mark_outbid_notified(
        tracked_id=p1_manual.id,
        competitor_order_id=3051,
        competitor_price=905,
        competitor_amount=2,
        notified_at=now + timedelta(minutes=3),
        expected_my_price=900,
        auction_type="request",
    )
    assert 3051 in {
        c.competitor_order_id
        for c in (await tracking_repo.list_competitors_for_tracked_ids([p1_manual.id]))[p1_manual.id]
    }
    await svc.sync_my_orders(
        auction_type="request",
        character_name="P2",
        location_id="0007",
        is_full_snapshot=False,
        raw_orders=[_raw_order(3051, item_id="T7_RUNE", location_id="0007", price=9_050_000)],
        now=now + timedelta(minutes=4),
    )
    assert await tracking_repo.list_competitors_for_tracked_ids([p1_manual.id]) == {}

    # 8. LEAST preserves best (lowest) competitor price for sell ("offer") orders + DB own-order guard.
    sell_order = await svc.create_order(
        TrackedOrderCreate(item_id="T7_RELIC", location_id="0007", auction_type="offer", my_price=2000)
    )
    watcher = OrderWatcherService(fake_event_bus)
    await watcher.reload_cache(tracking_repo)
    await watcher.handle_order_upserted(
        OrderUpsertedEvent(
            order_id=3060,
            item_id="T7_RELIC",
            location_id="0007",
            quality=1,
            auction_type="offer",
            unit_price=1950,
            amount=1,
            source="aodp_nats",
            observed_at=now,
        ),
        repo=tracking_repo,
        now=now,
    )
    await watcher.handle_order_upserted(
        OrderUpsertedEvent(
            order_id=3061,
            item_id="T7_RELIC",
            location_id="0007",
            quality=1,
            auction_type="offer",
            unit_price=1980,
            amount=1,
            source="aodp_nats",
            observed_at=now,
        ),
        repo=tracking_repo,
        now=now,
    )
    sell_db = await tracking_repo.get_by_id(sell_order.id)
    assert sell_db is not None and sell_db.last_notified_price == 1950

    # Newly created teammate order 3062 inserted AFTER cache reload must NOT trigger alert via DB guard.
    await svc.create_order(
        TrackedOrderCreate(
            item_id="T7_RELIC", location_id="0007", auction_type="offer", my_price=1900, my_order_id=3062
        )
    )
    tm_alerts, _ = await watcher.handle_order_upserted(
        OrderUpsertedEvent(
            order_id=3062,
            item_id="T7_RELIC",
            location_id="0007",
            quality=1,
            auction_type="offer",
            unit_price=1900,
            amount=1,
            source="aodp_nats",
            observed_at=now,
        ),
        repo=tracking_repo,
        now=now,
    )
    assert tm_alerts == []


async def test_int32_history_guard_market_service_loc_norm_and_ilike_escape(
    db_session: AsyncSession, fake_event_bus: FakeEventBus
) -> None:
    catalog_repo = CatalogRepository(db_session)
    market_repo = MarketRepository(db_session)
    ingest = IngestService(market_repo, catalog_repo, fake_event_bus)
    market_svc = MarketService(market_repo)

    # AlbionId > INT32_MAX must not crash ingest_histories.
    huge_hist = RawMarketHistoryPayload(
        AlbionId=9_999_999_999,
        AlbionIdString=None,
        LocationId="0007",
        QualityLevel=1,
        Timescale=0,
        MarketHistories=[RawMarketHistoryEntry(ItemAmount=1, SilverAmount=1000, Timestamp=639334728000000000)],
    )
    h_stats, _ = await ingest.ingest_histories([huge_hist], source="aodp_nats")
    assert h_stats.skipped == 1 and h_stats.accepted == 0

    # MarketService normalizes location_id ("7" -> "0007") and avoids cross-quality spread.
    now = datetime(2026, 12, 22, 12, 0, tzinfo=UTC)
    await market_repo.upsert_orders(
        [
            NormalizedMarketOrder(
                order_id=4001,
                item_id="T6_SWORD",
                location_id="0007",
                quality=1,
                auction_type="offer",
                unit_price=10_000,
                amount=1,
                expires_at=now + timedelta(days=5),
                source="aodp_nats",
            ),
            NormalizedMarketOrder(
                order_id=4002,
                item_id="T6_SWORD",
                location_id="0007",
                quality=5,
                auction_type="request",
                unit_price=15_000,
                amount=1,
                expires_at=now + timedelta(days=5),
                source="aodp_nats",
            ),
        ],
        now=now,
    )
    book = await market_svc.get_orderbook(item_id="T6_SWORD", location_id="7", quality=None, now=now)
    assert book.location_id == "0007"
    assert book.best_sell == 10_000 and book.best_buy == 15_000
    assert book.spread is None  # cross-quality spread suppressed

    with pytest.raises(ValidationError):
        await market_svc.get_history(
            item_id="T6_SWORD",
            location_id="7",
            since=datetime(9999, 12, 31, 23, 0, tzinfo=timezone(timedelta(hours=-5))),
        )

    # ILIKE escapes '_' and '%' literally.
    await catalog_repo.upsert_items(
        [
            CatalogItemRecord(
                unique_name="T4_RUNE", albion_index=10, name_en="Rune", name_ru="Руна", tier=4, enchant=0, category=None
            ),
            CatalogItemRecord(
                unique_name="T4XRUNE",
                albion_index=11,
                name_en="Other",
                name_ru="Другое",
                tier=4,
                enchant=0,
                category=None,
            ),
        ]
    )
    hits = await catalog_repo.search_items("T4_RUNE")
    assert [it.unique_name for it in hits] == ["T4_RUNE"]
    assert await catalog_repo.search_items("%") == []
