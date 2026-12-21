from datetime import UTC, datetime

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.repositories.tracking_repo import TrackingRepository
from app.schemas.aodp import RawMarketOrderPayload
from app.schemas.events import SUBJECT_ALERT_OUTBID, OrderUpsertedEvent
from app.schemas.tracking import TrackedOrderUpdate
from app.services.order_watcher_service import OrderWatcherService, TrackedOrderService
from tests.conftest import FakeEventBus

pytestmark = pytest.mark.integration


async def test_end_to_end_myorders_sync_watcher_antispam_escalation_and_reset(
    db_session: AsyncSession, fake_event_bus: FakeEventBus
) -> None:
    repo = TrackingRepository(db_session)
    tracked_service = TrackedOrderService(repo, fake_event_bus)
    watcher = OrderWatcherService(fake_event_bus)
    now = datetime(2026, 12, 21, 21, 0, tzinfo=UTC)

    # 1. Auto-sync own buy order at 2450 silver (my_client scale x10000), plus 1 mismatched offer counted as skipped.
    sync_res, _ = await tracked_service.sync_my_orders(
        auction_type="request",
        raw_orders=[
            RawMarketOrderPayload(
                Id=8001,
                ItemTypeId="T6_RUNE",
                LocationId="0007",
                QualityLevel=1,
                EnchantmentLevel=0,
                UnitPriceSilver=24_500_000,
                Amount=500,
                AuctionType="request",
                Expires="2027-01-20T12:00:00",
            ),
            RawMarketOrderPayload(
                Id=8099,
                ItemTypeId="T6_RUNE",
                LocationId="0007",
                QualityLevel=1,
                EnchantmentLevel=0,
                UnitPriceSilver=30_000_000,
                Amount=10,
                AuctionType="offer",  # mismatched side -> counted in skipped
                Expires="2027-01-20T12:00:00",
            ),
        ],
        is_full_snapshot=True,
        character_name="MainChar",
        location_id="0007",
        now=now,
    )
    assert sync_res.received == 2
    assert sync_res.synced == 1
    assert sync_res.skipped == 1
    assert await watcher.reload_cache(repo) == 1

    # 2. Own order echo must NEVER trigger self-alert.
    own_echo = OrderUpsertedEvent(
        order_id=8001,
        item_id="T6_RUNE",
        location_id="0007",
        quality=1,
        auction_type="request",
        unit_price=2451,
        amount=500,
        source="aodp_nats",
        observed_at=now,
    )
    alerts_0, pending_0 = await watcher.handle_order_upserted(own_echo, repo=repo, now=now)
    assert alerts_0 == [] and pending_0 is None

    # 3. Competitor undercuts by +1 silver with amount=1 -> MUST alert!
    comp_1 = own_echo.model_copy(update={"order_id": 9001, "unit_price": 2451, "amount": 1})
    alerts_1, pending_1 = await watcher.handle_order_upserted(comp_1, repo=repo, now=now)
    assert len(alerts_1) == 1
    assert alerts_1[0].diff == 1
    assert alerts_1[0].competitor_amount == 1
    watcher.apply_cache_update(pending_1)
    await watcher.publish_alerts(alerts_1)
    assert any(subj == SUBJECT_ALERT_OUTBID for subj, _ in fake_event_bus.published)

    # 4. Repeat at same price -> suppressed by antispam.
    alerts_rep, pending_rep = await watcher.handle_order_upserted(comp_1, repo=repo, now=now)
    assert alerts_rep == [] and pending_rep is None

    # 5. Competitor escalates further -> MUST re-alert!
    comp_2 = comp_1.model_copy(update={"order_id": 9002, "unit_price": 2455, "amount": 1})
    alerts_2, pending_2 = await watcher.handle_order_upserted(comp_2, repo=repo, now=now)
    assert len(alerts_2) == 1
    assert alerts_2[0].competitor_price == 2455
    assert alerts_2[0].diff == 5
    watcher.apply_cache_update(pending_2)

    # 6. User updates my_price -> resets last_notified_price and reactivates order.
    row = await repo.get_by_my_order_id(8001)
    assert row is not None and row.status == "outbid" and row.last_notified_price == 2455

    await tracked_service.update_order(row.id, TrackedOrderUpdate(my_price=2460), now=now)
    await watcher.reload_cache(repo)
    reloaded = await repo.get_by_my_order_id(8001)
    assert reloaded is not None and reloaded.status == "active" and reloaded.last_notified_price is None

    # Now competitor at 2461 (+1 over new price) alerts cleanly again.
    comp_3 = comp_2.model_copy(update={"order_id": 9003, "unit_price": 2461})
    alerts_3, pending_3 = await watcher.handle_order_upserted(comp_3, repo=repo, now=now)
    assert len(alerts_3) == 1
    assert alerts_3[0].diff == 1
    watcher.apply_cache_update(pending_3)
