"""Internal local NATS event bus abstraction and implementations."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from typing import Any, Protocol

from pydantic import BaseModel

logger = logging.getLogger(__name__)

EventHandler = Callable[[bytes], Awaitable[None]]


class EventBus(Protocol):
    """Protocol implemented by ``NatsEventBus``, ``NullEventBus``, and test fakes."""

    @property
    def is_connected(self) -> bool: ...

    async def connect(self) -> None: ...

    async def close(self) -> None: ...

    async def publish(self, subject: str, event: BaseModel) -> None: ...

    async def subscribe(self, subject: str, handler: EventHandler) -> None: ...


class NullEventBus:
    """No-op event bus used when internal NATS is not configured."""

    @property
    def is_connected(self) -> bool:
        return False

    async def connect(self) -> None:
        return None

    async def close(self) -> None:
        return None

    async def publish(self, subject: str, event: BaseModel) -> None:
        return None

    async def subscribe(self, subject: str, handler: EventHandler) -> None:
        return None


class NatsEventBus:
    """``nats-py`` backed internal event bus for decoupled worker communication."""

    def __init__(self, url: str, *, connect_timeout: float = 5.0) -> None:
        self._url = url
        self._connect_timeout = connect_timeout
        self._client: Any | None = None

    @property
    def is_connected(self) -> bool:
        """Return ``True`` while the underlying NATS client is connected."""
        return bool(self._client is not None and self._client.is_connected)

    async def connect(self) -> None:
        """Open connection to the local NATS server with automatic reconnect."""
        import nats

        if self._client is not None and self._client.is_connected:
            return
        self._client = await nats.connect(
            servers=[self._url],
            connect_timeout=self._connect_timeout,
            allow_reconnect=True,
            max_reconnect_attempts=-1,
            reconnect_time_wait=2,
        )
        logger.info("Connected to internal NATS event bus.")

    async def close(self) -> None:
        """Drain and close the internal NATS connection cleanly."""
        if self._client is None:
            return
        client = self._client
        self._client = None
        try:
            if client.is_connected:
                await client.drain()
            else:
                await client.close()
        except Exception as exc:  # pragma: no cover - defensive shutdown
            logger.warning("Error closing internal NATS connection: %s", exc)

    async def publish(self, subject: str, event: BaseModel) -> None:
        """Serialize a Pydantic event DTO as UTF-8 JSON and publish to ``subject``."""
        if self._client is None or not self._client.is_connected:
            logger.warning("Skipping publish to %s: internal NATS is not connected.", subject)
            return
        payload = event.model_dump_json().encode("utf-8")
        try:
            await self._client.publish(subject, payload)
        except Exception as exc:
            logger.warning("Failed to publish event to '%s': %s", subject, exc)

    async def subscribe(self, subject: str, handler: EventHandler) -> None:
        """Subscribe ``handler`` to ``subject``, isolating handler exceptions."""
        if self._client is None:
            raise RuntimeError("NatsEventBus must be connected before subscribing.")

        async def _dispatch(msg: Any) -> None:
            try:
                await handler(msg.data)
            except Exception:
                logger.exception("Unhandled error in NATS handler for subject '%s'.", subject)

        await self._client.subscribe(subject, cb=_dispatch)
