"""Resilient subscriber for public AODP NATS ``.deduped`` streams."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
from contextlib import suppress
from typing import Any

from pydantic import ValidationError

from app.schemas.aodp import RawGoldPricePayload, RawMarketHistoryPayload, RawMarketOrderPayload

logger = logging.getLogger(__name__)

SUBJECT_MARKET_ORDERS = "marketorders.deduped"
SUBJECT_MARKET_HISTORIES = "markethistories.deduped"
SUBJECT_GOLD_PRICES = "goldprices.deduped"
_SUB_PENDING_MSGS_LIMIT = 4096
_SUB_PENDING_BYTES_LIMIT = 8 * 1024 * 1024

OrderCallback = Callable[[RawMarketOrderPayload], Awaitable[None]]
HistoryCallback = Callable[[RawMarketHistoryPayload], Awaitable[None]]
GoldCallback = Callable[[RawGoldPricePayload], Awaitable[None]]


def _decode_json_object(raw: bytes, subject: str) -> dict[str, Any] | None:
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError) as exc:
        logger.warning("Skipping malformed JSON on '%s' (%d bytes): %s", subject, len(raw), exc)
        return None
    if not isinstance(parsed, dict):
        logger.warning("Skipping non-object JSON payload on '%s' (%s).", subject, type(parsed).__name__)
        return None
    return parsed


class AodpNatsClient:
    """Connects to public AODP NATS and routes validated payloads to callbacks."""

    def __init__(
        self,
        url: str,
        *,
        connect_timeout: float = 10.0,
        connect_retries: int = 5,
        retry_base_delay: float = 1.0,
    ) -> None:
        self._url = url
        self._connect_timeout = connect_timeout
        self._connect_retries = connect_retries
        self._retry_base_delay = retry_base_delay
        self._client: Any | None = None

    @property
    def is_connected(self) -> bool:
        """Return ``True`` while connected to public AODP NATS."""
        return bool(self._client is not None and self._client.is_connected)

    async def connect_and_subscribe(
        self,
        *,
        on_order: OrderCallback,
        on_history: HistoryCallback,
        on_gold: GoldCallback,
    ) -> None:
        """Connect to AODP NATS with auto-reconnect and register ``.deduped`` subscriptions."""
        from nats.aio.client import Client as NatsClient

        async def _handle_order(msg: Any) -> None:
            data = _decode_json_object(msg.data, SUBJECT_MARKET_ORDERS)
            if data is None:
                return
            try:
                payload = RawMarketOrderPayload.model_validate(data)
            except ValidationError as exc:
                logger.warning("Skipping invalid order payload on '%s': %s", SUBJECT_MARKET_ORDERS, exc.error_count())
                return
            try:
                await on_order(payload)
            except Exception:
                logger.exception("Error handling AODP market order message.")

        async def _handle_history(msg: Any) -> None:
            data = _decode_json_object(msg.data, SUBJECT_MARKET_HISTORIES)
            if data is None:
                return
            try:
                payload = RawMarketHistoryPayload.model_validate(data)
            except ValidationError as exc:
                logger.warning(
                    "Skipping invalid history payload on '%s': %s", SUBJECT_MARKET_HISTORIES, exc.error_count()
                )
                return
            try:
                await on_history(payload)
            except Exception:
                logger.exception("Error handling AODP market history message.")

        async def _handle_gold(msg: Any) -> None:
            data = _decode_json_object(msg.data, SUBJECT_GOLD_PRICES)
            if data is None:
                return
            try:
                payload = RawGoldPricePayload.model_validate(data)
            except ValidationError as exc:
                logger.warning("Skipping invalid gold payload on '%s': %s", SUBJECT_GOLD_PRICES, exc.error_count())
                return
            try:
                await on_gold(payload)
            except Exception:
                logger.exception("Error handling AODP gold price message.")

        async def _on_error(exc: Exception) -> None:
            logger.warning("AODP NATS client error: %s", exc)

        async def _on_disconnect() -> None:
            logger.warning("Disconnected from AODP NATS (%s).", self._url.split("@")[-1])

        async def _on_closed() -> None:
            logger.warning("AODP NATS connection closed (%s).", self._url.split("@")[-1])

        async def _on_reconnect() -> None:
            logger.info("Reconnected to AODP NATS (%s).", self._url.split("@")[-1])

        logger.info("Connecting to AODP NATS (%s).", self._url.split("@")[-1])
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
                        reconnect_time_wait=3,
                        error_cb=_on_error,
                        disconnected_cb=_on_disconnect,
                        reconnected_cb=_on_reconnect,
                        closed_cb=_on_closed,
                    ),
                    timeout=self._connect_timeout,
                )
                self._client = nc
                break
            except BaseException as exc:
                with suppress(Exception):
                    await nc.close()
                if not isinstance(exc, Exception):
                    raise
                last_exc = exc
                if attempt >= self._connect_retries:
                    break
                delay = min(self._retry_base_delay * (2**attempt), 15.0)
                logger.warning(
                    "AODP NATS connect attempt %d/%d failed (%s); retrying in %.1fs.",
                    attempt + 1,
                    self._connect_retries + 1,
                    exc,
                    delay,
                )
                await asyncio.sleep(delay)
        if self._client is None:
            if last_exc is not None:
                raise last_exc
            raise RuntimeError("AODP NATS client failed to initialize without an exception")
        await self._client.subscribe(
            SUBJECT_MARKET_ORDERS,
            cb=_handle_order,
            pending_msgs_limit=_SUB_PENDING_MSGS_LIMIT,
            pending_bytes_limit=_SUB_PENDING_BYTES_LIMIT,
        )
        await self._client.subscribe(
            SUBJECT_MARKET_HISTORIES,
            cb=_handle_history,
            pending_msgs_limit=_SUB_PENDING_MSGS_LIMIT,
            pending_bytes_limit=_SUB_PENDING_BYTES_LIMIT,
        )
        await self._client.subscribe(
            SUBJECT_GOLD_PRICES,
            cb=_handle_gold,
            pending_msgs_limit=_SUB_PENDING_MSGS_LIMIT,
            pending_bytes_limit=_SUB_PENDING_BYTES_LIMIT,
        )

    async def close(self) -> None:
        """Drain and close the AODP NATS connection."""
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
            logger.warning("Error closing AODP NATS connection: %s", exc)
