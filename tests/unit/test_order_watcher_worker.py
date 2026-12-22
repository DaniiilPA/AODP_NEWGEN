import asyncio
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock

import pytest

from app.schemas.events import SUBJECT_ALERT_OUTBID, OrderUpsertedEvent, OutbidAlertEvent, TrackedChangedEvent
from app.workers.order_watcher import OrderWatcherWorker
from tests.conftest import FakeEventBus


@pytest.mark.asyncio
async def test_order_watcher_worker_handles_malformed_and_dispatches_alerts() -> None:
    fake_session = AsyncMock()

    @asynccontextmanager
    async def fake_session_factory() -> Any:
        yield fake_session

    fake_bus = FakeEventBus()
    worker = OrderWatcherWorker(session_factory=fake_session_factory, event_bus=fake_bus)  # type: ignore[arg-type]

    fake_alert = OutbidAlertEvent(
        tracked_order_id=uuid.uuid4(),
        item_id="T6_RUNE",
        location_id="0007",
        quality=1,
        auction_type="request",
        my_price=2450,
        competitor_price=2451,
        competitor_amount=1,
        competitor_order_id=9001,
        diff=1,
        source="aodp_nats",
        detected_at=datetime(2026, 12, 21, 21, 0, tzinfo=UTC),
    )

    watcher_mock = AsyncMock()
    watcher_mock.reload_cache.return_value = 1
    watcher_mock.recheck_active_orders_against_market.return_value = ([], [])
    watcher_mock.apply_cache_update = lambda _upd: None
    watcher_mock.handle_order_upserted.return_value = ([fake_alert], object())

    async def _publish(alerts: list[OutbidAlertEvent]) -> None:
        for alert in alerts:
            await fake_bus.publish(SUBJECT_ALERT_OUTBID, alert)

    watcher_mock.publish_alerts.side_effect = _publish
    worker._watcher = watcher_mock

    # Malformed payload skipped without calling service.
    assert await worker.handle_order_event_bytes(b"{broken-json") == 0
    assert watcher_mock.handle_order_upserted.await_count == 0

    valid_event = OrderUpsertedEvent(
        order_id=9001,
        item_id="T6_RUNE",
        location_id="0007",
        quality=1,
        auction_type="request",
        unit_price=2451,
        amount=1,
        source="aodp_nats",
        observed_at=datetime(2026, 12, 21, 21, 0, tzinfo=UTC),
    )
    assert await worker.handle_order_event_bytes(valid_event.model_dump_json().encode("utf-8")) == 1
    assert any(subj == SUBJECT_ALERT_OUTBID for subj, _ in fake_bus.published)

    assert (
        await worker.handle_tracked_changed_bytes(
            TrackedChangedEvent(changed_at=datetime(2026, 12, 21, 21, 0, tzinfo=UTC)).model_dump_json().encode("utf-8")
        )
        == 1
    )

    # Malformed TrackedChangedEvent still triggers reload cleanly.
    assert await worker.handle_tracked_changed_bytes(b"{bad") == 1

    stop_event = asyncio.Event()
    stop_event.set()
    await worker.run(stop_event)
    assert watcher_mock.reload_cache.await_count >= 3


@pytest.mark.asyncio
async def test_order_watcher_worker_does_not_mutate_cache_when_commit_fails() -> None:
    fake_session = AsyncMock()
    fake_session.commit.side_effect = RuntimeError("db commit failed")

    @asynccontextmanager
    async def fake_session_factory() -> Any:
        yield fake_session

    fake_bus = FakeEventBus()
    worker = OrderWatcherWorker(session_factory=fake_session_factory, event_bus=fake_bus)  # type: ignore[arg-type]

    fake_alert = OutbidAlertEvent(
        tracked_order_id=uuid.uuid4(),
        item_id="T6_RUNE",
        location_id="0007",
        quality=1,
        auction_type="request",
        my_price=2450,
        competitor_price=2451,
        competitor_amount=1,
        competitor_order_id=9001,
        diff=1,
        source="aodp_nats",
        detected_at=datetime(2026, 12, 21, 21, 0, tzinfo=UTC),
    )

    applied: list[object] = []
    watcher_mock = AsyncMock()
    watcher_mock.apply_cache_update = applied.append
    watcher_mock.handle_order_upserted.return_value = ([fake_alert], object())
    worker._watcher = watcher_mock

    valid_event = OrderUpsertedEvent(
        order_id=9001,
        item_id="T6_RUNE",
        location_id="0007",
        quality=1,
        auction_type="request",
        unit_price=2451,
        amount=1,
        source="aodp_nats",
        observed_at=datetime(2026, 12, 21, 21, 0, tzinfo=UTC),
    )
    with pytest.raises(RuntimeError, match="db commit failed"):
        await worker.handle_order_event_bytes(valid_event.model_dump_json().encode("utf-8"))

    # Cache must NOT have been mutated and alert must NOT have been published.
    assert applied == []
    assert fake_bus.published == []
