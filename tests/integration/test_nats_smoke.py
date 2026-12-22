import asyncio
import uuid
from datetime import UTC, datetime

import pytest

from app.infra.nats_bus import NatsEventBus
from app.schemas.events import TrackedChangedEvent

pytestmark = pytest.mark.integration


async def test_real_nats_event_bus_roundtrip() -> None:
    """Verify real local NATS (``nats://127.0.0.1:4222``) connect, pub/sub, and drain."""
    subject = f"albion.test.smoke.{uuid.uuid4().hex}"
    received: list[TrackedChangedEvent] = []
    got_event = asyncio.Event()

    bus = NatsEventBus("nats://127.0.0.1:4222", connect_timeout=3.0, connect_retries=2, retry_base_delay=0.2)
    try:
        await bus.connect()
        assert bus.is_connected is True

        async def _handler(raw: bytes) -> None:
            received.append(TrackedChangedEvent.model_validate_json(raw))
            got_event.set()

        await bus.subscribe(subject, _handler)
        sent = TrackedChangedEvent(reason="smoke", changed_at=datetime.now(UTC))
        await bus.publish(subject, sent)

        await asyncio.wait_for(got_event.wait(), timeout=3.0)
        assert len(received) == 1
        assert received[0].reason == "smoke"
    finally:
        await bus.close()
        assert bus.is_connected is False
