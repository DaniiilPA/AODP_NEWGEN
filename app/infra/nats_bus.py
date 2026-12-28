"""Internal local NATS event bus abstraction and implementations."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from contextlib import suppress
from typing import Any, Protocol

from pydantic import BaseModel

logger = logging.getLogger(__name__)
_SUB_PENDING_MSGS_LIMIT = 4096
_SUB_PENDING_BYTES_LIMIT = 8 * 1024 * 1024

EventHandler = Callable[[bytes], Awaitable[None]]
ReconnectCallback = Callable[[], Awaitable[None]]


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

    def __init__(
        self,
        url: str,
        *,
        connect_timeout: float = 5.0,
        connect_retries: int = 5,
        retry_base_delay: float = 1.0,
        on_reconnect: ReconnectCallback | None = None,
    ) -> None:
        self._url = url
        self._connect_timeout = connect_timeout
        self._connect_retries = connect_retries
        self._retry_base_delay = retry_base_delay
        self._on_reconnect = on_reconnect
        self._client: Any | None = None

    @property
    def is_connected(self) -> bool:
        """Return ``True`` while the underlying NATS client is connected."""
        return bool(self._client is not None and self._client.is_connected)

    async def connect(self) -> None:
        """Open connection to the local NATS server with bounded retry and auto-reconnect."""
        from nats.aio.client import Client as NatsClient

        if self._client is not None and self._client.is_connected:
            return

        async def _on_error(exc: Exception) -> None:
            logger.warning("Internal NATS error: %s", exc)

        async def _on_disconnect() -> None:
            logger.warning("Disconnected from internal NATS event bus.")

        async def _on_closed() -> None:
            logger.warning("Internal NATS connection closed.")

        async def _on_reconnect() -> None:
            logger.info("Reconnected to internal NATS event bus.")
            if self._on_reconnect is not None:
                try:
                    await self._on_reconnect()
                except Exception:
                    logger.exception("Error inside internal NATS on_reconnect callback.")

        last_exc: Exception | None = None
        for attempt in range(self._connect_retries + 1):
            nc = NatsClient()
            try:
                await asyncio.wait_for(
                    nc.connect(
                        servers=[self._url],
                        connect_timeout=max(1, int(self._connect_timeout)),
                        allow_reconnect=True,
                        max_reconnect_attempts=-1,
                        reconnect_time_wait=2,
                        error_cb=_on_error,
                        disconnected_cb=_on_disconnect,
                        reconnected_cb=_on_reconnect,
                        closed_cb=_on_closed,
                    ),
                    timeout=self._connect_timeout,
                )
                self._client = nc
                logger.info("Connected to internal NATS event bus.")
                return
            except BaseException as exc:
                with suppress(Exception):
                    await nc.close()
                if not isinstance(exc, Exception):
                    raise
                last_exc = exc
                if attempt >= self._connect_retries:
                    break
                delay = min(self._retry_base_delay * (2**attempt), 10.0)
                logger.warning(
                    "Internal NATS connect attempt %d/%d failed (%s); retrying in %.1fs.",
                    attempt + 1,
                    self._connect_retries + 1,
                    exc,
                    delay,
                )
                await asyncio.sleep(delay)
        if last_exc is not None:
            raise last_exc
        raise RuntimeError("Internal NATS connect failed without an exception")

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

        await self._client.subscribe(
            subject,
            cb=_dispatch,
            pending_msgs_limit=_SUB_PENDING_MSGS_LIMIT,
            pending_bytes_limit=_SUB_PENDING_BYTES_LIMIT,
        )
