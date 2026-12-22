"""Pure AODP payload normalization aligned with verified Stage 0 fixtures.

Verified contract rules (see ``.agents/skills/aodp-contracts/SKILL.md``):
- ``aodp_nats`` sends whole silver (divide by ``1``) and integer ``LocationId`` (e.g., ``2004``).
- ``my_client`` (HTTP ``-i`` / ``myorders.ingest``) sends silver scaled by ``10_000``
  (divide by ``10_000``) and string ``LocationId`` (e.g., ``"1002"``).
- Market history ``Timestamp`` values are .NET ticks (100ns intervals since ``0001-01-01T00:00:00Z``).
- Order ``Expires`` values are naive ISO-8601 UTC strings.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal

MarketSource = Literal["aodp_nats", "my_client"]
AuctionType = Literal["request", "offer"]

HTTP_SILVER_SCALE = 10_000
_DOTNET_EPOCH = datetime(1, 1, 1, tzinfo=UTC)
_MIN_VALID_TICKS = 504_911_232_000_000_000  # 1601-01-01 UTC
_MAX_VALID_TICKS = 3_155_378_975_999_999_999  # 9999-12-31 23:59:59 UTC
_MAX_LOCATION_ID_LEN = 64
_MAX_ITEM_ID_LEN = 128
_MAX_PG_INTEGER = 2_147_483_647
_MAX_PG_BIGINT = 9_223_372_036_854_775_807


@dataclass(frozen=True, slots=True)
class NormalizedMarketOrder:
    """Clean whole-silver market order ready for PostgreSQL UPSERT."""

    order_id: int
    item_id: str
    location_id: str
    quality: int
    auction_type: AuctionType
    unit_price: int
    amount: int
    expires_at: datetime
    source: MarketSource


@dataclass(frozen=True, slots=True)
class NormalizedMarketHistory:
    """Clean market history bucket ready for PostgreSQL UPSERT."""

    item_id: str
    location_id: str
    quality: int
    timescale: int
    bucket_timestamp: datetime
    item_count: int
    avg_price: int
    source: MarketSource


@dataclass(frozen=True, slots=True)
class NormalizedGoldPrice:
    """Clean gold price observation ready for PostgreSQL UPSERT."""

    recorded_at: datetime
    price: int


def normalize_location_id(raw: str | int) -> str | None:
    """Normalize ``LocationId`` from ``int | str`` to a zero-padded string.

    Examples:
        - ``7`` -> ``"0007"``
        - ``2004`` -> ``"2004"``
        - ``"0007"`` -> ``"0007"``
        - ``"7"`` -> ``"0007"``
        - ``"3013-Auction2"`` -> ``"3013-Auction2"``
    """
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        if raw < 0:
            return None
        formatted = f"{raw:04d}" if raw < 10_000 else str(raw)
        return formatted if len(formatted) <= _MAX_LOCATION_ID_LEN else None

    stripped = raw.strip()
    if not stripped or len(stripped) > _MAX_LOCATION_ID_LEN:
        return None
    if stripped.isascii() and stripped.isdigit() and len(stripped) < 4:
        return stripped.zfill(4)
    return stripped


def normalize_price(raw_price: int, source: MarketSource) -> int | None:
    """Normalize raw price to whole silver using the verified source scale."""
    if isinstance(raw_price, bool) or raw_price <= 0:
        return None
    whole_silver = raw_price // HTTP_SILVER_SCALE if source == "my_client" else raw_price
    if whole_silver <= 0 or whole_silver > _MAX_PG_BIGINT:
        return None
    return whole_silver


def dotnet_ticks_to_datetime(ticks: int) -> datetime | None:
    """Convert .NET ticks (100ns intervals since ``0001-01-01Z``) to UTC ``datetime``."""
    if isinstance(ticks, bool) or ticks < _MIN_VALID_TICKS or ticks > _MAX_VALID_TICKS:
        return None
    try:
        return _DOTNET_EPOCH + timedelta(microseconds=ticks // 10)
    except OverflowError:
        return None


def parse_timestamp_utc(raw: str | int) -> datetime | None:
    """Parse an ISO-8601 string or .NET ticks integer as timezone-aware UTC."""
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return dotnet_ticks_to_datetime(raw)
    stripped = raw.strip()
    if not stripped:
        return None
    candidate = f"{stripped[:-1]}+00:00" if stripped.endswith("Z") else stripped
    try:
        parsed = datetime.fromisoformat(candidate)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    try:
        return parsed.astimezone(UTC)
    except OverflowError:
        return None


def normalize_market_order(
    *,
    order_id: int,
    item_type_id: str,
    location_id: str | int,
    quality_level: int,
    unit_price_silver: int,
    amount: int,
    auction_type: str,
    expires: str,
    source: MarketSource,
) -> NormalizedMarketOrder | None:
    """Validate and normalize a single market order, returning ``None`` on invalid fields."""
    if isinstance(order_id, bool) or order_id <= 0 or order_id > _MAX_PG_BIGINT:
        return None
    item_id = item_type_id.strip()
    if not item_id or len(item_id) > _MAX_ITEM_ID_LEN:
        return None
    norm_location = normalize_location_id(location_id)
    if norm_location is None:
        return None
    if isinstance(quality_level, bool) or not (1 <= quality_level <= 5):
        return None
    if auction_type not in ("request", "offer"):
        return None
    if isinstance(amount, bool) or amount <= 0 or amount > _MAX_PG_INTEGER:
        return None
    unit_price = normalize_price(unit_price_silver, source)
    if unit_price is None:
        return None
    expires_at = parse_timestamp_utc(expires)
    if expires_at is None:
        return None

    return NormalizedMarketOrder(
        order_id=order_id,
        item_id=item_id,
        location_id=norm_location,
        quality=quality_level,
        auction_type=auction_type,  # type: ignore[arg-type]
        unit_price=unit_price,
        amount=amount,
        expires_at=expires_at,
        source=source,
    )


def normalize_market_histories(
    *,
    albion_id: int,
    albion_id_string: str | None,
    location_id: str | int,
    quality_level: int,
    entries: Sequence[tuple[int, int, int]],
    source: MarketSource,
    timescale: int = 0,
    item_id_resolver: Callable[[int], str | None] | None = None,
) -> list[NormalizedMarketHistory]:
    """Normalize a batch of ``(ItemAmount, SilverAmount, Timestamp)`` history buckets.

    If ``albion_id_string`` is absent (as in HTTP ``-i`` uploads), ``item_id_resolver``
    is called with ``albion_id`` to look up ``items.unique_name``.
    """
    if isinstance(timescale, bool) or timescale < 0 or timescale > 32_767:
        return []
    item_id: str | None = albion_id_string.strip() if isinstance(albion_id_string, str) else None
    if not item_id and item_id_resolver is not None:
        resolved = item_id_resolver(albion_id)
        item_id = resolved.strip() if resolved else None
    if not item_id or len(item_id) > _MAX_ITEM_ID_LEN:
        return []

    norm_location = normalize_location_id(location_id)
    if norm_location is None:
        return []
    if isinstance(quality_level, bool) or not (1 <= quality_level <= 5):
        return []

    normalized: list[NormalizedMarketHistory] = []
    for item_amount, silver_amount, timestamp_ticks in entries:
        if (
            isinstance(item_amount, bool)
            or item_amount < 0
            or item_amount > _MAX_PG_INTEGER
            or isinstance(silver_amount, bool)
            or silver_amount < 0
        ):
            continue
        bucket_ts = dotnet_ticks_to_datetime(timestamp_ticks)
        if bucket_ts is None:
            continue
        scaled_silver = silver_amount // HTTP_SILVER_SCALE if source == "my_client" else silver_amount
        if scaled_silver < 0:
            continue
        avg_price = (scaled_silver // item_amount) if item_amount > 0 else 0
        if avg_price > _MAX_PG_BIGINT:
            continue
        normalized.append(
            NormalizedMarketHistory(
                item_id=item_id,
                location_id=norm_location,
                quality=quality_level,
                timescale=timescale,
                bucket_timestamp=bucket_ts,
                item_count=item_amount,
                avg_price=avg_price,
                source=source,
            )
        )
    return normalized


def normalize_gold_prices(
    *,
    price: int | None,
    timestamp: str | int | None,
    prices: Sequence[int],
    timestamps: Sequence[str | int],
) -> list[NormalizedGoldPrice]:
    """Normalize gold prices from either single-point or parallel-list payload shapes."""
    pairs: list[tuple[int, str | int]] = []
    if price is not None and timestamp is not None:
        pairs.append((price, timestamp))
    for p, ts in zip(prices, timestamps, strict=False):
        pairs.append((p, ts))

    results: list[NormalizedGoldPrice] = []
    for raw_price, raw_ts in pairs:
        if isinstance(raw_price, bool) or raw_price <= 0 or raw_price > _MAX_PG_INTEGER:
            continue
        recorded_at = parse_timestamp_utc(raw_ts)
        if recorded_at is None:
            continue
        results.append(NormalizedGoldPrice(recorded_at=recorded_at, price=raw_price))
    return results
