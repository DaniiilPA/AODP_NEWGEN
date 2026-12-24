import uuid
from collections.abc import AsyncGenerator
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies import get_event_bus
from app.core.config import settings
from app.core.normalization import NormalizedGoldPrice, NormalizedMarketHistory, NormalizedMarketOrder
from app.db.session import get_db_session
from app.main import create_app
from app.repositories.market_repo import MarketRepository
from app.repositories.tracking_repo import TrackingRepository
from app.schemas.aodp import RawMarketOrderPayload
from app.schemas.events import SUBJECT_TRACKED_RESOLVED, OrderUpsertedEvent
from app.schemas.tracking import IgnoredItemCreate, TrackedOrderCreate, TrackedOrderUpdate
from app.services.order_watcher_service import OrderWatcherService, TrackedOrderService
from tests.conftest import FakeEventBus

pytestmark = pytest.mark.integration


async def _make_client(db_session: AsyncSession, fake_event_bus: FakeEventBus) -> httpx.AsyncClient:
    app = create_app(event_bus=fake_event_bus)

    async def _override_session() -> AsyncGenerator[AsyncSession, None]:
        yield db_session

    app.dependency_overrides[get_db_session] = _override_session
    app.dependency_overrides[get_event_bus] = lambda: fake_event_bus
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


async def test_multi_token_ingest_and_client_heartbeats(
    db_session: AsyncSession,
    fake_event_bus: FakeEventBus,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret_pc1 = "pc1-secret-token-at-least-16-chars"
    secret_pc2 = "pc2-secret-token-at-least-16-chars"
    monkeypatch.setattr(settings, "INGEST_SECRETS", f"daniil:{secret_pc1},friend:{secret_pc2}")

    async with await _make_client(db_session, fake_event_bus) as client:
        bad = await client.post("/invalid-secret-value-123/marketorders.ingest", json={"Orders": []})
        assert bad.status_code == 403

        r1 = await client.post(f"/{secret_pc1}/marketorders.ingest", json={"Orders": []})
        r2 = await client.post(
            f"/{secret_pc2}/myorders.ingest",
            json={"AuctionType": "request", "IsFullSnapshot": False, "Orders": []},
        )
        r3 = await client.post(f"/{secret_pc1}/marketorders.ingest", json={"Orders": []})
        assert r1.status_code == 200 and r2.status_code == 200 and r3.status_code == 200

    heartbeats = await TrackingRepository(db_session).list_heartbeats()
    by_label = {h.client_label: h for h in heartbeats}
    assert set(by_label.keys()) == {"daniil", "friend"}
    assert by_label["daniil"].total_requests == 2
    assert by_label["daniil"].last_endpoint == "marketorders.ingest"
    assert by_label["friend"].total_requests == 1
    assert by_label["friend"].last_endpoint == "myorders.ingest"


async def test_snapshot_scope_empty_snapshot_and_ignore_rules(
    db_session: AsyncSession, fake_event_bus: FakeEventBus
) -> None:
    repo = TrackingRepository(db_session)
    service = TrackedOrderService(repo, fake_event_bus)
    now = datetime(2026, 12, 22, 0, 0, tzinfo=UTC)

    # Blacklist T4_RUNE globally so auto_sync starts it as ignored.
    await service.add_ignored_item(IgnoredItemCreate(item_id="T4_RUNE"), now=now)

    # Sync 2 orders on Alt1 in Martlock (3008) + 1 order on Alt1 in Bridgewatch (2004) + 1 order on Alt2 in Martlock.
    await service.sync_my_orders(
        auction_type="request",
        character_name="Alt1",
        location_id="3008",
        is_full_snapshot=True,
        raw_orders=[
            RawMarketOrderPayload(
                Id=101,
                ItemTypeId="T5_SOUL",
                LocationId="3008",
                QualityLevel=1,
                UnitPriceSilver=20_000_000,
                Amount=10,
                AuctionType="request",
                Expires="2027-01-20T12:00:00",
            ),
            RawMarketOrderPayload(
                Id=102,
                ItemTypeId="T4_RUNE",
                LocationId="3008",
                QualityLevel=1,
                UnitPriceSilver=1_000_000,
                Amount=50,
                AuctionType="request",
                Expires="2027-01-20T12:00:00",
            ),
        ],
        now=now,
    )
    await service.sync_my_orders(
        auction_type="request",
        character_name="Alt1",
        location_id="2004",
        is_full_snapshot=True,
        raw_orders=[
            RawMarketOrderPayload(
                Id=103,
                ItemTypeId="T5_SOUL",
                LocationId="2004",
                QualityLevel=1,
                UnitPriceSilver=20_000_000,
                Amount=10,
                AuctionType="request",
                Expires="2027-01-20T12:00:00",
            )
        ],
        now=now,
    )
    await service.sync_my_orders(
        auction_type="request",
        character_name="Alt2",
        location_id="3008",
        is_full_snapshot=True,
        raw_orders=[
            RawMarketOrderPayload(
                Id=104,
                ItemTypeId="T5_SOUL",
                LocationId="3008",
                QualityLevel=1,
                UnitPriceSilver=20_000_000,
                Amount=10,
                AuctionType="request",
                Expires="2027-01-20T12:00:00",
            )
        ],
        now=now,
    )

    row_102 = await repo.get_by_my_order_id(102)
    assert row_102 is not None and row_102.status == "ignored"

    # Empty full snapshot for (Alt1, 3008, request) closes 101 (emitting resolved) and retires vanished 102 (ignored)
    # to 'done' without resolved event; keeps 103 (2004) and 104 (Alt2)!
    res, resolved = await service.sync_my_orders(
        auction_type="request",
        character_name="Alt1",
        location_id="3008",
        is_full_snapshot=True,
        raw_orders=[],
        now=now + timedelta(minutes=5),
    )
    assert res.closed == 1
    assert len(resolved) == 1 and resolved[0].reason == "closed"

    r101 = await repo.get_by_my_order_id(101)
    r102 = await repo.get_by_my_order_id(102)
    r103 = await repo.get_by_my_order_id(103)
    r104 = await repo.get_by_my_order_id(104)
    assert r101 is not None and r101.status == "done"
    assert r102 is not None and r102.status == "done"
    assert r103 is not None and r103.status == "active"
    assert r104 is not None and r104.status == "active"

    # Re-syncing a blacklisted order keeps it ignored (never reactivates it).
    await service.sync_my_orders(
        auction_type="request",
        character_name="Alt1",
        location_id="3008",
        is_full_snapshot=False,
        raw_orders=[
            RawMarketOrderPayload(
                Id=102,
                ItemTypeId="T4_RUNE",
                LocationId="3008",
                QualityLevel=1,
                UnitPriceSilver=1_500_000,
                Amount=50,
                AuctionType="request",
                Expires="2027-01-20T12:00:00",
            )
        ],
        now=now + timedelta(minutes=10),
    )
    r102_after = await repo.get_by_my_order_id(102)
    assert r102_after is not None and r102_after.status == "ignored" and r102_after.my_price == 150


async def test_repeat_outbids_top5_summary_team_exclusion_and_resolved_event(
    db_session: AsyncSession, fake_event_bus: FakeEventBus
) -> None:
    tracking_repo = TrackingRepository(db_session)
    market_repo = MarketRepository(db_session)
    tracked_service = TrackedOrderService(tracking_repo, fake_event_bus)
    watcher = OrderWatcherService(fake_event_bus)
    now = datetime(2026, 12, 22, 0, 0, tzinfo=UTC)
    expires = now + timedelta(days=7)

    # Own orders across two characters (501 and 502) — neither should trigger alerts on the other.
    o1 = await tracked_service.create_order(
        TrackedOrderCreate(
            item_id="T6_RELIC",
            location_id="3008",
            quality=1,
            auction_type="request",
            my_price=2450,
            my_order_id=501,
            character_name="CraftAlt1",
        )
    )
    await tracked_service.create_order(
        TrackedOrderCreate(
            item_id="T6_RELIC",
            location_id="3008",
            quality=1,
            auction_type="request",
            my_price=2600,
            my_order_id=502,
            character_name="CraftAlt2",
        )
    )
    assert await watcher.reload_cache(tracking_repo) == 2

    # Teammate's order 502 at 2600 must NOT trigger alert for 501.
    teammate_evt = OrderUpsertedEvent(
        order_id=502,
        item_id="T6_RELIC",
        location_id="3008",
        quality=1,
        auction_type="request",
        unit_price=2600,
        amount=50,
        source="aodp_nats",
        observed_at=now,
    )
    alerts_tm, _ = await watcher.handle_order_upserted(
        teammate_evt, repo=tracking_repo, market_repo=market_repo, now=now
    )
    assert alerts_tm == []

    # Seed 6 competing orders in market_orders so top-5 truncation + totals are exercised.
    comp_orders = [
        NormalizedMarketOrder(
            order_id=900 + i,
            item_id="T6_RELIC",
            location_id="3008",
            quality=1,
            auction_type="request",
            unit_price=2451 + (i % 2),  # 2451 or 2452
            amount=10 * (i + 1),
            expires_at=expires,
            source="aodp_nats",
        )
        for i in range(6)
    ]
    await market_repo.upsert_orders(comp_orders, now=now)

    # First real competitor (900 at 2451) -> outbid_count=1, total_count=6, top-5 returned.
    evt1 = OrderUpsertedEvent(
        order_id=900,
        item_id="T6_RELIC",
        location_id="3008",
        quality=1,
        auction_type="request",
        unit_price=2451,
        amount=10,
        source="aodp_nats",
        observed_at=now,
    )
    alerts1, pend1 = await watcher.handle_order_upserted(evt1, repo=tracking_repo, market_repo=market_repo, now=now)
    assert len(alerts1) == 1
    assert alerts1[0].outbid_count == 1
    assert alerts1[0].character_name == "CraftAlt1"
    assert alerts1[0].total_competitors_count == 6
    assert alerts1[0].total_competitors_amount == sum(10 * (i + 1) for i in range(6))
    assert len(alerts1[0].competitors) == 5
    watcher.apply_cache_update(pend1)

    # Duplicate repeat of 900 at 2451 -> suppressed.
    alerts_dup, _ = await watcher.handle_order_upserted(evt1, repo=tracking_repo, market_repo=market_repo, now=now)
    assert alerts_dup == []

    # Repeat of 902 (already recorded from evt1 top-5 snapshot) -> suppressed.
    evt_seen = evt1.model_copy(update={"order_id": 902, "amount": 30})
    alerts_seen, _ = await watcher.handle_order_upserted(evt_seen, repo=tracking_repo, market_repo=market_repo, now=now)
    assert alerts_seen == []

    # Second genuinely unseen competitor 999 at the SAME price (2451) -> outbid_count=2!
    evt2 = evt1.model_copy(update={"order_id": 999, "amount": 30})
    alerts2, pend2 = await watcher.handle_order_upserted(evt2, repo=tracking_repo, market_repo=market_repo, now=now)
    assert len(alerts2) == 1
    assert alerts2[0].outbid_count == 2
    watcher.apply_cache_update(pend2)

    # Repricing resets outbid_count, clears competitors, and emits TrackedResolvedEvent.
    updated, resolved_evt = await tracked_service.update_order(o1.id, TrackedOrderUpdate(my_price=2460), now=now)
    assert updated.outbid_count == 0
    assert updated.status == "active"
    assert resolved_evt is not None and resolved_evt.reason == "repriced" and resolved_evt.new_price == 2460
    await tracked_service.notify_resolved([resolved_evt])
    assert any(subj == SUBJECT_TRACKED_RESOLVED for subj, _ in fake_event_bus.published)

    comps_after = await tracking_repo.list_competitors_for_tracked_ids([o1.id])
    assert comps_after == {}


async def test_daily_ttl_cleanup_preserves_ignored_orders(db_session: AsyncSession) -> None:
    market_repo = MarketRepository(db_session)
    tracking_repo = TrackingRepository(db_session)
    now = datetime(2026, 12, 22, 0, 0, tzinfo=UTC)

    await market_repo.upsert_histories(
        [
            NormalizedMarketHistory(
                item_id="T5_SOUL",
                location_id="3008",
                quality=1,
                timescale=0,
                bucket_timestamp=now - timedelta(days=15),
                item_count=10,
                avg_price=100,
                source="aodp_nats",
            ),
            NormalizedMarketHistory(
                item_id="T5_SOUL",
                location_id="3008",
                quality=1,
                timescale=0,
                bucket_timestamp=now - timedelta(days=10),
                item_count=10,
                avg_price=100,
                source="aodp_nats",
            ),
            NormalizedMarketHistory(
                item_id="T5_SOUL",
                location_id="3008",
                quality=1,
                timescale=1,
                bucket_timestamp=now - timedelta(days=61),
                item_count=10,
                avg_price=100,
                source="aodp_nats",
            ),
            NormalizedMarketHistory(
                item_id="T5_SOUL",
                location_id="3008",
                quality=1,
                timescale=1,
                bucket_timestamp=now - timedelta(days=30),
                item_count=10,
                avg_price=100,
                source="aodp_nats",
            ),
        ]
    )
    await market_repo.upsert_gold_prices(
        [
            NormalizedGoldPrice(recorded_at=now - timedelta(days=91), price=6000),
            NormalizedGoldPrice(recorded_at=now - timedelta(days=10), price=6100),
        ]
    )

    done_old = await tracking_repo.create(
        TrackedOrderCreate(item_id="T4_BAG", location_id="3008", auction_type="request", my_price=5000),
        location_id="3008",
    )
    await tracking_repo.update_order(done_old, TrackedOrderUpdate(status="done"), now=now - timedelta(days=31))
    ignored_old = await tracking_repo.create(
        TrackedOrderCreate(item_id="T4_RUNE", location_id="3008", auction_type="request", my_price=100),
        location_id="3008",
    )
    await tracking_repo.update_order(ignored_old, TrackedOrderUpdate(status="ignored"), now=now - timedelta(days=100))

    h_del = await market_repo.cleanup_stale_histories(intraday_ttl_days=14, daily_ttl_days=60, now=now)
    g_del = await market_repo.cleanup_stale_gold_prices(ttl_days=90, now=now)
    o_del = await tracking_repo.cleanup_old_done_orders(ttl_days=30, now=now)

    assert h_del == 2
    assert g_del == 1
    assert o_del == 1
    assert await tracking_repo.get_by_id(done_old.id) is None
    assert await tracking_repo.get_by_id(ignored_old.id) is not None


async def test_ignored_items_api_endpoints(db_session: AsyncSession, fake_event_bus: FakeEventBus) -> None:
    async with await _make_client(db_session, fake_event_bus) as client:
        add = await client.post(
            "/api/v1/tracked-orders/ignored-items",
            json={"item_id": "T4_RUNE", "location_id": "7"},
        )
        assert add.status_code == 201
        assert add.json()["location_id"] == "0007"

        listed = await client.get("/api/v1/tracked-orders/ignored-items")
        assert listed.status_code == 200
        assert len(listed.json()) == 1

        deleted = await client.delete(
            "/api/v1/tracked-orders/ignored-items",
            params={"item_id": "T4_RUNE", "location_id": "0007"},
        )
        assert deleted.status_code == 204

        missing = await client.delete(
            "/api/v1/tracked-orders/ignored-items",
            params={"item_id": "T4_RUNE", "location_id": "0007"},
        )
        assert missing.status_code == 404


async def test_mark_outbid_race_guard_unscoped_snapshot_and_helper_repos(
    db_session: AsyncSession, fake_event_bus: FakeEventBus
) -> None:
    repo = TrackingRepository(db_session)
    service = TrackedOrderService(repo, fake_event_bus)
    now = datetime(2026, 12, 22, 1, 0, tzinfo=UTC)

    # 1. mark_outbid_notified must return None (no FK error, no ghost alert) for deleted or ignored orders.
    missing_res = await repo.mark_outbid_notified(
        tracked_id=uuid.uuid4(),
        competitor_order_id=9999,
        competitor_price=1001,
        competitor_amount=5,
        notified_at=now,
    )
    assert missing_res is None

    order = await repo.create(
        TrackedOrderCreate(
            item_id="T6_SOUL",
            location_id="3008",
            auction_type="request",
            my_price=1000,
            my_order_id=601,
            character_name="Alt1",
        ),
        location_id="3008",
    )
    await repo.update_order(order, TrackedOrderUpdate(status="ignored"), now=now)
    ignored_res = await repo.mark_outbid_notified(
        tracked_id=order.id,
        competitor_order_id=9998,
        competitor_price=1001,
        competitor_amount=5,
        notified_at=now,
    )
    assert ignored_res is None
    assert await repo.list_competitors_for_tracked_ids([order.id]) == {}

    # 2. Full snapshot missing character_name/location_id MUST NOT close active auto_sync orders.
    await service.sync_my_orders(
        auction_type="request",
        character_name="Alt1",
        location_id="3008",
        is_full_snapshot=True,
        raw_orders=[
            RawMarketOrderPayload(
                Id=602,
                ItemTypeId="T5_RELIC",
                LocationId="3008",
                QualityLevel=1,
                UnitPriceSilver=20_000_000,
                Amount=10,
                AuctionType="request",
                Expires="2027-01-20T12:00:00",
            )
        ],
        now=now,
    )
    unscoped_res, unscoped_resolved = await service.sync_my_orders(
        auction_type="request",
        is_full_snapshot=True,
        raw_orders=[],
        now=now + timedelta(minutes=1),
    )
    assert unscoped_res.closed == 0
    assert unscoped_resolved == []
    r602 = await repo.get_by_my_order_id(602)
    assert r602 is not None and r602.status == "active"

    # 3. Manual order synced with same my_order_id keeps origin='manual'.
    manual = await repo.create(
        TrackedOrderCreate(
            item_id="T4_BAG",
            location_id="3008",
            auction_type="request",
            my_price=5000,
            my_order_id=603,
            character_name="Alt1",
        ),
        location_id="3008",
    )
    await service.sync_my_orders(
        auction_type="request",
        character_name="Alt1",
        location_id="3008",
        is_full_snapshot=True,
        raw_orders=[
            RawMarketOrderPayload(
                Id=603,
                ItemTypeId="T4_BAG",
                LocationId="3008",
                QualityLevel=1,
                UnitPriceSilver=51_000_000,
                Amount=2,
                AuctionType="request",
                Expires="2027-01-20T12:00:00",
            )
        ],
        now=now + timedelta(minutes=2),
    )
    m_after = await repo.get_by_id(manual.id)
    assert m_after is not None and m_after.origin == "manual" and m_after.my_price == 5100

    # 4. tracked_order_alerts + tg_chat_settings roundtrip.
    await repo.upsert_alert(tracked_id=manual.id, chat_id=101, message_id=5001, now=now)
    await repo.upsert_alert(tracked_id=manual.id, chat_id=102, message_id=5002, now=now)
    alerts = await repo.get_alerts_for_order(manual.id)
    assert {a.chat_id: a.message_id for a in alerts} == {101: 5001, 102: 5002}
    await repo.delete_alerts_for_order(manual.id)
    assert await repo.get_alerts_for_order(manual.id) == []

    assert await repo.is_chat_paused(101) is False
    await repo.set_chat_paused(chat_id=101, is_paused=True, now=now)
    assert await repo.is_chat_paused(101) is True
    assert await repo.list_paused_chat_ids() == {101}
    await repo.set_chat_paused(chat_id=101, is_paused=False, now=now)
    assert await repo.is_chat_paused(101) is False
