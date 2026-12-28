import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from app.infra.aodp_nats_client import (
    SUBJECT_GOLD_PRICES,
    SUBJECT_MARKET_HISTORIES,
    SUBJECT_MARKET_ORDERS,
    AodpNatsClient,
)
from app.infra.nats_bus import NatsEventBus, NullEventBus
from app.schemas.aodp import RawGoldPricePayload, RawMarketHistoryPayload, RawMarketOrderPayload
from app.schemas.events import TrackedChangedEvent
from app.workers.nats_ingestor import NatsIngestorWorker
from tests.conftest import FakeEventBus


@pytest.mark.asyncio
async def test_aodp_nats_client_isolates_malformed_and_callback_errors(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    import nats.aio.client as nats_client_mod

    handlers: dict[str, Callable[[Any], Awaitable[None]]] = {}

    class FakeNats:
        def __init__(self) -> None:
            self.is_connected = True
            self.drained = False

        async def connect(self, **_kwargs: Any) -> None:
            self.is_connected = True

        async def subscribe(self, subject: str, cb: Callable[[Any], Awaitable[None]], **kwargs: Any) -> None:
            assert kwargs.get("pending_msgs_limit") == 4096
            assert kwargs.get("pending_bytes_limit") == 8 * 1024 * 1024
            handlers[subject] = cb

        async def drain(self) -> None:
            self.drained = True

        async def close(self) -> None:
            self.is_connected = False

    fake_nc = FakeNats()
    monkeypatch.setattr(nats_client_mod, "Client", lambda: fake_nc)

    received_orders: list[RawMarketOrderPayload] = []
    received_histories: list[RawMarketHistoryPayload] = []
    received_gold: list[RawGoldPricePayload] = []

    async def on_order(payload: RawMarketOrderPayload) -> None:
        received_orders.append(payload)
        if payload.Id == 2:
            raise RuntimeError("boom in callback")

    async def on_history(payload: RawMarketHistoryPayload) -> None:
        received_histories.append(payload)

    async def on_gold(payload: RawGoldPricePayload) -> None:
        received_gold.append(payload)

    client = AodpNatsClient("nats://public:supersecretpassword@nats.example:34222")
    with caplog.at_level(logging.INFO):
        await client.connect_and_subscribe(on_order=on_order, on_history=on_history, on_gold=on_gold)

    assert "supersecretpassword" not in caplog.text
    assert "nats.example:34222" in caplog.text

    # Malformed / non-UTF-8 / non-object / validation error must all be skipped without raising.
    order_cb = handlers[SUBJECT_MARKET_ORDERS]
    await order_cb(SimpleNamespace(data=b"\xff\xfe"))
    await order_cb(SimpleNamespace(data=b"{bad"))
    await order_cb(SimpleNamespace(data=b"[1, 2, 3]"))
    await order_cb(SimpleNamespace(data=b'{"Id": 1, "QualityLevel": 99}'))

    valid_order = {
        "Id": 1,
        "ItemTypeId": "T4_BUTTER",
        "LocationId": 2004,
        "QualityLevel": 1,
        "EnchantmentLevel": 0,
        "UnitPriceSilver": 111,
        "Amount": 10,
        "AuctionType": "request",
        "Expires": "2027-01-20T12:00:00",
    }
    await order_cb(SimpleNamespace(data=json.dumps(valid_order).encode("utf-8")))
    await order_cb(SimpleNamespace(data=json.dumps({**valid_order, "Id": 2}).encode("utf-8")))
    assert [o.Id for o in received_orders] == [1, 2]

    hist_cb = handlers[SUBJECT_MARKET_HISTORIES]
    await hist_cb(SimpleNamespace(data=b"{broken"))
    await hist_cb(SimpleNamespace(data=b'{"AlbionId": "not-int"}'))
    await hist_cb(
        SimpleNamespace(
            data=json.dumps(
                {"AlbionId": 939, "AlbionIdString": "T4_BUTTER", "LocationId": 2004, "QualityLevel": 1}
            ).encode("utf-8")
        )
    )
    assert len(received_histories) == 1

    gold_cb = handlers[SUBJECT_GOLD_PRICES]
    await gold_cb(SimpleNamespace(data=b"null"))
    await gold_cb(SimpleNamespace(data=b'{"Price": "oops"}'))
    await gold_cb(
        SimpleNamespace(data=json.dumps({"Price": 7500, "Timestamp": "2026-12-21T18:00:00Z"}).encode("utf-8"))
    )
    assert len(received_gold) == 1

    await client.close()
    assert fake_nc.drained is True


@pytest.mark.asyncio
async def test_nats_event_bus_handles_publish_failure_and_null_bus(monkeypatch: pytest.MonkeyPatch) -> None:
    from datetime import UTC, datetime

    import nats.aio.client as nats_client_mod

    null_bus = NullEventBus()
    await null_bus.connect()
    await null_bus.publish("test", TrackedChangedEvent(changed_at=datetime(2026, 12, 21, tzinfo=UTC)))
    await null_bus.subscribe("test", AsyncMock())
    await null_bus.close()

    bus = NatsEventBus("nats://localhost:4222")
    with pytest.raises(RuntimeError):
        await bus.subscribe("test", AsyncMock())

    # Publish while disconnected logs warning and returns cleanly.
    await bus.publish("test", TrackedChangedEvent(changed_at=datetime(2026, 12, 21, tzinfo=UTC)))

    class FlakyNats:
        is_connected = True

        def __init__(self) -> None:
            self.cb: Callable[[Any], Awaitable[None]] | None = None

        async def connect(self, **_kwargs: Any) -> None:
            self.is_connected = True

        async def publish(self, subject: str, payload: bytes) -> None:
            raise ConnectionError("transient disconnect")

        async def subscribe(self, subject: str, cb: Callable[[Any], Awaitable[None]], **kwargs: Any) -> None:
            assert kwargs.get("pending_msgs_limit") == 4096
            assert kwargs.get("pending_bytes_limit") == 8 * 1024 * 1024
            self.cb = cb

        async def drain(self) -> None:
            return None

        async def close(self) -> None:
            self.is_connected = False

    flaky = FlakyNats()
    monkeypatch.setattr(nats_client_mod, "Client", lambda: flaky)
    await bus.connect()
    # Must NOT raise even though client.publish raises ConnectionError.
    await bus.publish("albion.order.upserted", TrackedChangedEvent(changed_at=datetime(2026, 12, 21, tzinfo=UTC)))

    async def failing_handler(_data: bytes) -> None:
        raise ValueError("handler failed")

    await bus.subscribe("albion.order.upserted", failing_handler)
    assert flaky.cb is not None
    await flaky.cb(SimpleNamespace(data=b"{}"))
    await bus.close()


@pytest.mark.asyncio
async def test_nats_ingestor_worker_batch_flush_and_shutdown_order(monkeypatch: pytest.MonkeyPatch) -> None:
    events: list[str] = []

    fake_session = AsyncMock()

    @asynccontextmanager
    async def fake_session_factory() -> Any:
        yield fake_session

    fake_bus = FakeEventBus()

    class FakeAodpClient:
        is_connected = True

        async def connect_and_subscribe(self, **_kwargs: Any) -> None:
            events.append("aodp_connect")

        async def close(self) -> None:
            events.append("aodp_close")

    orig_bus_close = fake_bus.close

    async def tracked_bus_close() -> None:
        events.append("bus_close")
        await orig_bus_close()

    fake_bus.close = tracked_bus_close  # type: ignore[method-assign]

    worker = NatsIngestorWorker(
        session_factory=fake_session_factory,  # type: ignore[arg-type]
        event_bus=fake_bus,
        aodp_client=FakeAodpClient(),  # type: ignore[arg-type]
        batch_size=2,
        flush_interval_seconds=60.0,
        cleanup_interval_seconds=60.0,
    )

    mock_service = AsyncMock()
    mock_service.ingest_orders.return_value = (SimpleNamespace(received=2, accepted=2, skipped=0), [])
    mock_service.ingest_histories.return_value = (SimpleNamespace(received=1, accepted=1, skipped=0), [])
    mock_service.ingest_gold_prices.return_value = SimpleNamespace(received=1, accepted=1, skipped=0)
    mock_service.cleanup_stale_orders.return_value = 3

    monkeypatch.setattr("app.workers.nats_ingestor.IngestService", lambda *_args, **_kwargs: mock_service)

    sample = RawMarketOrderPayload(
        Id=10,
        ItemTypeId="T4_BUTTER",
        LocationId=2004,
        QualityLevel=1,
        UnitPriceSilver=111,
        Amount=10,
        AuctionType="request",
        Expires="2027-01-20T12:00:00",
    )

    # First order stays buffered; second triggers immediate batch flush.
    await worker.handle_order(sample)
    assert mock_service.ingest_orders.await_count == 0
    await worker.handle_order(sample.model_copy(update={"Id": 11}))
    assert mock_service.ingest_orders.await_count == 1

    await worker.handle_history(
        RawMarketHistoryPayload(AlbionId=939, AlbionIdString="T4_BUTTER", LocationId=2004, QualityLevel=1)
    )
    assert mock_service.ingest_histories.await_count == 0  # buffered until batch threshold or flush
    await worker.flush_pending_histories()
    assert mock_service.ingest_histories.await_count == 1

    await worker.handle_gold(RawGoldPricePayload(Price=7500, Timestamp="2026-12-21T18:00:00Z"))
    assert mock_service.ingest_gold_prices.await_count == 1

    assert await worker.run_cleanup() == 3

    # Buffer one pending order and verify shutdown drains AODP before final flush before bus close.
    await worker.handle_order(sample.model_copy(update={"Id": 12}))
    orig_flush = worker.flush_pending_orders

    async def tracked_flush() -> int:
        events.append("final_flush")
        return await orig_flush()

    worker.flush_pending_orders = tracked_flush  # type: ignore[method-assign]

    stop_event = asyncio.Event()
    stop_event.set()
    await worker.run(stop_event)

    assert events.index("aodp_close") < events.index("final_flush") < events.index("bus_close")


@pytest.mark.asyncio
async def test_nats_clients_timeout_after_connect_retries_and_close_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import nats.aio.client as nats_client_mod

    created_clients: list[Any] = []

    class HangingNatsClient:
        def __init__(self) -> None:
            self.is_connected = False
            self.closed = False
            self.connect_kwargs: dict[str, Any] = {}
            created_clients.append(self)

        async def connect(self, **kwargs: Any) -> None:
            self.connect_kwargs = kwargs
            # Simulate nats-py infinite initial reconnect loop when max_reconnect_attempts=-1
            await asyncio.Future()

        async def close(self) -> None:
            self.closed = True

    monkeypatch.setattr(nats_client_mod, "Client", HangingNatsClient)

    # 1. NatsEventBus.connect() times out after connect_retries + 1 attempts and closes every client.
    bus = NatsEventBus("nats://127.0.0.1:4222", connect_timeout=0.05, connect_retries=2, retry_base_delay=0.01)
    with pytest.raises(TimeoutError):
        await bus.connect()
    assert len(created_clients) == 3
    assert all(c.closed for c in created_clients)
    assert all(
        c.connect_kwargs.get("allow_reconnect") is True and c.connect_kwargs.get("max_reconnect_attempts") == -1
        for c in created_clients
    )
    assert bus.is_connected is False

    # 2. AodpNatsClient.connect_and_subscribe() also times out cleanly and closes every client.
    created_clients.clear()
    aodp = AodpNatsClient(
        "nats://public:secret@127.0.0.1:34222",
        connect_timeout=0.05,
        connect_retries=1,
        retry_base_delay=0.01,
    )
    with pytest.raises(TimeoutError):
        await aodp.connect_and_subscribe(
            on_order=AsyncMock(),
            on_history=AsyncMock(),
            on_gold=AsyncMock(),
        )
    assert len(created_clients) == 2
    assert all(c.closed for c in created_clients)
    assert all(
        c.connect_kwargs.get("allow_reconnect") is True and c.connect_kwargs.get("max_reconnect_attempts") == -1
        for c in created_clients
    )
    assert aodp.is_connected is False


@pytest.mark.asyncio
async def test_nats_ingestor_backoff_prevents_retry_storm_and_preserves_history_batch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.workers import nats_ingestor as ni_mod

    clock = [100.0]
    monkeypatch.setattr(ni_mod.time, "monotonic", lambda: clock[0])

    db_down = True
    order_attempts = 0
    history_attempts = 0

    class DummySession:
        async def commit(self) -> None:
            return None

    @asynccontextmanager
    async def session_factory() -> Any:
        yield DummySession()

    class FlakyIngestService:
        def __init__(self, *_args: Any, **_kwargs: Any) -> None:
            pass

        async def ingest_orders(self, batch: list[Any], **_kwargs: Any) -> tuple[Any, list[Any]]:
            nonlocal order_attempts
            order_attempts += 1
            if db_down:
                raise RuntimeError("postgres restarting")
            return SimpleNamespace(received=len(batch), accepted=len(batch), skipped=0), []

        async def publish_orders(self, _persisted: list[Any]) -> None:
            return None

        async def ingest_histories(self, batch: list[Any], **_kwargs: Any) -> tuple[Any, list[Any]]:
            nonlocal history_attempts
            history_attempts += 1
            if db_down:
                raise RuntimeError("postgres restarting")
            return SimpleNamespace(received=len(batch), accepted=len(batch), skipped=0), []

        async def publish_histories(self, _persisted: list[Any]) -> None:
            return None

    monkeypatch.setattr(ni_mod, "IngestService", FlakyIngestService)

    worker = NatsIngestorWorker(
        session_factory=session_factory,  # type: ignore[arg-type]
        event_bus=FakeEventBus(),
        aodp_client=AsyncMock(),
        batch_size=2,
        history_batch_size=2,
        max_buffer_size=5,
        max_history_buffer_size=5,
        retry_backoff_base_seconds=2.0,
        retry_backoff_max_seconds=15.0,
    )

    sample_order = RawMarketOrderPayload(
        Id=1,
        ItemTypeId="T4_RUNE",
        LocationId=2004,
        QualityLevel=1,
        EnchantmentLevel=0,
        UnitPriceSilver=100,
        Amount=10,
        AuctionType="request",
        Expires="2027-01-20T12:00:00",
    )
    sample_hist = RawMarketHistoryPayload(
        AlbionId=939,
        AlbionIdString="T4_RUNE",
        LocationId=2004,
        QualityLevel=1,
    )

    # First order batch fails -> enters 2s backoff; subsequent orders MUST NOT storm DB
    await worker.handle_order(sample_order)
    with pytest.raises(RuntimeError, match="postgres restarting"):
        await worker.handle_order(sample_order.model_copy(update={"Id": 2}))
    assert order_attempts == 1

    for idx in range(3, 8):
        await worker.handle_order(sample_order.model_copy(update={"Id": idx}))
    assert order_attempts == 1
    assert await worker.flush_pending_orders(respect_backoff=True) == 0
    assert order_attempts == 1
    assert len(worker._order_buffer) == 5  # bounded to max_buffer_size during backoff

    # History batch also preserves failed items and backs off
    await worker.handle_history(sample_hist)
    with pytest.raises(RuntimeError, match="postgres restarting"):
        await worker.handle_history(sample_hist)
    assert history_attempts == 1
    assert len(worker._history_buffer) == 2
    await worker.handle_history(sample_hist)
    assert history_attempts == 1  # no storm during backoff
    assert await worker.flush_pending_histories(respect_backoff=True) == 0

    # Once backoff expires and Postgres recovers, buffered orders & histories flush cleanly
    db_down = False
    clock[0] += 2.5
    assert await worker.flush_pending_orders(respect_backoff=True) == 5
    assert await worker.flush_pending_histories(respect_backoff=True) == 3
    assert worker._order_retry_failures == 0
    assert worker._history_retry_failures == 0
