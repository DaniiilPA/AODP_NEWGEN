"""Async HTTP client for Albion Online Data Project (AODP) REST price fallback.

Quotes fetched here are stored strictly in ``aodp_price_snapshots`` and NEVER
inserted into ``market_orders``.
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Protocol
from urllib.parse import quote

import httpx

from app.core.exceptions import UpstreamServiceError

logger = logging.getLogger(__name__)

MAX_AODP_URL_LENGTH = 2500
MAX_AODP_RESPONSE_BYTES = 4 * 1024 * 1024
DEFAULT_AODP_TOTAL_BUDGET_SECONDS = 25.0
_INT64_MAX = 9_223_372_036_854_775_807

AODP_LOCATION_ID_TO_NAME: dict[str, str] = {
    "0007": "Thetford",
    "1002": "Lymhurst",
    "2004": "Bridgewatch",
    "3008": "Martlock",
    "4002": "Fort Sterling",
    "3005": "Caerleon",
    "5003": "Brecilien",
    "3003": "Black Market",
}
AODP_CITY_NAME_TO_ID: dict[str, str] = {name.casefold(): loc_id for loc_id, name in AODP_LOCATION_ID_TO_NAME.items()}


@dataclass(frozen=True, slots=True)
class AodpPriceEntry:
    """Normalized quote returned by AODP REST ``/api/v2/stats/prices``."""

    item_id: str
    location_id: str
    quality: int
    sell_price_min: int | None
    sell_price_min_at: datetime | None
    buy_price_max: int | None
    buy_price_max_at: datetime | None


class AodpPartialFetchError(UpstreamServiceError):
    """Raised when chunk ``k > 0`` fails after earlier AODP chunks already succeeded."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int = 502,
        entries: list[AodpPriceEntry],
        succeeded_item_ids: list[str],
        failed_chunk_index: int,
        total_chunks: int,
    ) -> None:
        super().__init__(message, status_code=status_code)
        self.entries = entries
        self.succeeded_item_ids = succeeded_item_ids
        self.failed_chunk_index = failed_chunk_index
        self.total_chunks = total_chunks


class AodpPriceFetcherProtocol(Protocol):
    """Protocol for fetching fallback market quotes from AODP REST API."""

    async def fetch_prices(
        self,
        item_ids: Sequence[str],
        *,
        location_ids: Sequence[str],
        qualities: Sequence[int] = (1,),
    ) -> list[AodpPriceEntry]: ...


def _parse_aodp_datetime(raw: object) -> datetime | None:
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip()
    if not cleaned or cleaned.startswith("0001-01-01"):
        return None
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(cleaned)
        return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)
    except (ValueError, OverflowError):
        return None


def _parse_positive_int(raw: object) -> int | None:
    if isinstance(raw, bool) or not isinstance(raw, int):
        return None
    return raw if 0 < raw <= _INT64_MAX else None


def _chunk_aodp_price_requests(
    base_url: str,
    item_ids: Sequence[str],
    *,
    location_ids: Sequence[str],
    qualities: Sequence[int] = (1,),
    max_url_length: int = MAX_AODP_URL_LENGTH,
) -> list[tuple[list[str], str]]:
    """Split ``item_ids`` into ``(raw_chunk_item_ids, url)`` pairs guaranteed ``<= max_url_length`` chars."""
    clean_base = base_url.rstrip("/")
    city_names = [AODP_LOCATION_ID_TO_NAME[loc_id] for loc_id in location_ids if loc_id in AODP_LOCATION_ID_TO_NAME]
    if not city_names or not item_ids:
        return []

    locs_param = quote(",".join(city_names), safe=",")
    quals_param = ",".join(str(q) for q in sorted(set(qualities)) if 1 <= q <= 5) or "1"
    prefix = f"{clean_base}/api/v2/stats/prices/"
    suffix = f".json?locations={locs_param}&qualities={quals_param}"

    unique_items = list(dict.fromkeys(item.strip() for item in item_ids if item.strip() and len(item.strip()) <= 128))
    chunks: list[tuple[list[str], str]] = []
    current_raw: list[str] = []
    current_encoded: list[str] = []
    current_items_len = 0

    for item_id in unique_items:
        encoded = quote(item_id, safe="@_")
        added_len = len(encoded) + (1 if current_encoded else 0)
        projected = len(prefix) + current_items_len + added_len + len(suffix)
        if current_encoded and projected > max_url_length:
            chunks.append((current_raw, f"{prefix}{','.join(current_encoded)}{suffix}"))
            current_raw = [item_id]
            current_encoded = [encoded]
            current_items_len = len(encoded)
        else:
            current_raw.append(item_id)
            current_encoded.append(encoded)
            current_items_len += added_len

    if current_encoded:
        chunks.append((current_raw, f"{prefix}{','.join(current_encoded)}{suffix}"))
    return chunks


def chunk_aodp_price_urls(
    base_url: str,
    item_ids: Sequence[str],
    *,
    location_ids: Sequence[str],
    qualities: Sequence[int] = (1,),
    max_url_length: int = MAX_AODP_URL_LENGTH,
) -> list[str]:
    """Split ``item_ids`` into AODP REST URLs guaranteed to be ``<= max_url_length`` chars."""
    return [
        url
        for _, url in _chunk_aodp_price_requests(
            base_url,
            item_ids,
            location_ids=location_ids,
            qualities=qualities,
            max_url_length=max_url_length,
        )
    ]


class AodpRestClient:
    """Bounded async client for AODP REST API v2 price quotes."""

    def __init__(
        self,
        *,
        base_url: str,
        timeout_seconds: float = 15.0,
        max_total_seconds: float = DEFAULT_AODP_TOTAL_BUDGET_SECONDS,
        max_response_bytes: int = MAX_AODP_RESPONSE_BYTES,
        max_url_length: int = MAX_AODP_URL_LENGTH,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._timeout = timeout_seconds
        self._max_total_seconds = max_total_seconds
        self._max_response_bytes = max_response_bytes
        self._max_url_length = max_url_length
        self._transport = transport

    async def _fetch_chunk_json(
        self,
        client: httpx.AsyncClient,
        url: str,
        *,
        deadline: float,
    ) -> object:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise UpstreamServiceError("AODP REST API request exceeded total time budget.", status_code=504)
        per_req_timeout = min(self._timeout, remaining)
        try:
            async with client.stream("GET", url, timeout=per_req_timeout) as response:
                response.raise_for_status()
                raw_len = response.headers.get("content-length")
                if raw_len is not None:
                    try:
                        if int(raw_len) > self._max_response_bytes:
                            raise UpstreamServiceError(
                                "AODP REST API response exceeded maximum allowed size.",
                                status_code=502,
                            )
                    except ValueError:
                        pass
                buf = bytearray()
                async for chunk in response.aiter_bytes():
                    if time.monotonic() > deadline:
                        raise UpstreamServiceError("AODP REST API request exceeded total time budget.", status_code=504)
                    if len(buf) + len(chunk) > self._max_response_bytes:
                        raise UpstreamServiceError(
                            "AODP REST API response exceeded maximum allowed size.",
                            status_code=502,
                        )
                    buf.extend(chunk)
        except UpstreamServiceError:
            raise
        except httpx.HTTPStatusError as exc:
            status_code = exc.response.status_code
            logger.warning("AODP REST API returned HTTP %d.", status_code)
            raise UpstreamServiceError(
                f"AODP REST API returned HTTP {status_code}.",
                status_code=503 if status_code in (429, 503) else 502,
            ) from exc
        except httpx.TimeoutException as exc:
            logger.warning("AODP REST API request timed out: %s", type(exc).__name__)
            raise UpstreamServiceError("AODP REST API request timed out.", status_code=504) from exc
        except httpx.HTTPError as exc:
            logger.warning("AODP REST API request failed: %s", type(exc).__name__)
            raise UpstreamServiceError("AODP REST API request failed.", status_code=502) from exc

        try:
            return json.loads(buf)
        except ValueError as exc:
            logger.warning("AODP REST API returned invalid JSON.")
            raise UpstreamServiceError("AODP REST API returned invalid JSON.", status_code=502) from exc

    async def fetch_prices(
        self,
        item_ids: Sequence[str],
        *,
        location_ids: Sequence[str],
        qualities: Sequence[int] = (1,),
    ) -> list[AodpPriceEntry]:
        """Fetch latest AODP REST price snapshots across ``location_ids`` with URL chunking.

        If chunk ``k > 0`` fails after earlier chunks already succeeded, raises
        ``AodpPartialFetchError`` carrying the already-collected entries and item IDs
        so callers can persist partial progress instead of discarding earlier chunks.
        """
        chunks = _chunk_aodp_price_requests(
            self._base_url,
            item_ids,
            location_ids=location_ids,
            qualities=qualities,
            max_url_length=self._max_url_length,
        )
        if not chunks:
            return []

        deadline = time.monotonic() + self._max_total_seconds
        results: list[AodpPriceEntry] = []
        succeeded_items: list[str] = []
        async with httpx.AsyncClient(
            timeout=self._timeout,
            follow_redirects=True,
            transport=self._transport,
        ) as client:
            for chunk_idx, (chunk_item_ids, url) in enumerate(chunks):
                try:
                    payload = await self._fetch_chunk_json(client, url, deadline=deadline)
                except UpstreamServiceError as exc:
                    if succeeded_items:
                        logger.warning(
                            "AODP REST chunk %d/%d failed after %d items succeeded (%s).",
                            chunk_idx + 1,
                            len(chunks),
                            len(succeeded_items),
                            exc.message,
                        )
                        raise AodpPartialFetchError(
                            exc.message,
                            status_code=exc.status_code,
                            entries=results,
                            succeeded_item_ids=succeeded_items,
                            failed_chunk_index=chunk_idx,
                            total_chunks=len(chunks),
                        ) from exc
                    raise
                succeeded_items.extend(chunk_item_ids)
                if not isinstance(payload, list):
                    logger.warning("Unexpected non-list payload from AODP REST API.")
                    continue
                for raw in payload:
                    if not isinstance(raw, dict):
                        continue
                    raw_item = raw.get("item_id")
                    raw_city = raw.get("city")
                    if not isinstance(raw_item, str) or not isinstance(raw_city, str):
                        continue
                    item_id = raw_item.strip()
                    city_name = raw_city.strip()
                    if not item_id or len(item_id) > 128:
                        continue
                    location_id = AODP_CITY_NAME_TO_ID.get(city_name.casefold())
                    raw_quality = raw.get("quality")
                    quality = raw_quality if isinstance(raw_quality, int) and not isinstance(raw_quality, bool) else 1
                    if location_id is None or not (1 <= quality <= 5):
                        continue

                    sell_min = _parse_positive_int(raw.get("sell_price_min"))
                    buy_max = _parse_positive_int(raw.get("buy_price_max"))
                    sell_at = _parse_aodp_datetime(raw.get("sell_price_min_date")) if sell_min is not None else None
                    buy_at = _parse_aodp_datetime(raw.get("buy_price_max_date")) if buy_max is not None else None
                    results.append(
                        AodpPriceEntry(
                            item_id=item_id,
                            location_id=location_id,
                            quality=quality,
                            sell_price_min=sell_min,
                            sell_price_min_at=sell_at,
                            buy_price_max=buy_max,
                            buy_price_max_at=buy_at,
                        )
                    )
        return results
