"""Read-side market query use-cases computing top-of-book spreads and summaries."""

from datetime import UTC, datetime

from app.core.exceptions import ValidationError
from app.core.normalization import normalize_location_id
from app.repositories.market_repo import MarketRepository
from app.schemas.market import (
    MarketHistoryPoint,
    MarketHistoryResponse,
    MarketStatsResponse,
    OrderBookEntry,
    OrderBookResponse,
)


class MarketService:
    """Orchestrates read-only market queries over ``MarketRepository``."""

    def __init__(self, market_repo: MarketRepository) -> None:
        self._market_repo = market_repo

    async def get_orderbook(
        self,
        *,
        item_id: str,
        location_id: str,
        quality: int | None = None,
        limit: int = 50,
        now: datetime | None = None,
    ) -> OrderBookResponse:
        """Return sorted non-expired sell/buy orders plus ``best_sell``, ``best_buy``, and ``spread``."""
        norm_location = normalize_location_id(location_id)
        if norm_location is None:
            raise ValidationError("Invalid location_id")
        sell_rows, buy_rows = await self._market_repo.get_orderbook(
            item_id=item_id,
            location_id=norm_location,
            quality=quality,
            limit=limit,
            now=now or datetime.now(UTC),
        )
        sell_entries = [OrderBookEntry.model_validate(row) for row in sell_rows]
        buy_entries = [OrderBookEntry.model_validate(row) for row in buy_rows]

        best_sell = sell_entries[0].unit_price if sell_entries else None
        best_buy = buy_entries[0].unit_price if buy_entries else None
        spread = (
            (best_sell - best_buy)
            if (
                best_sell is not None
                and best_buy is not None
                and (quality is not None or sell_entries[0].quality == buy_entries[0].quality)
            )
            else None
        )

        return OrderBookResponse(
            item_id=item_id,
            location_id=norm_location,
            quality=quality,
            best_sell=best_sell,
            best_buy=best_buy,
            spread=spread,
            sell_orders=sell_entries,
            buy_orders=buy_entries,
        )

    async def get_history(
        self,
        *,
        item_id: str,
        location_id: str,
        quality: int | None = None,
        timescale: int | None = None,
        since: datetime | None = None,
        limit: int = 100,
    ) -> MarketHistoryResponse:
        """Return market history buckets filtered by optional quality, timescale, and start time."""
        norm_location = normalize_location_id(location_id)
        if norm_location is None:
            raise ValidationError("Invalid location_id")
        normalized_since: datetime | None = None
        if since is not None:
            try:
                normalized_since = since.replace(tzinfo=UTC) if since.tzinfo is None else since.astimezone(UTC)
            except OverflowError as exc:
                raise ValidationError("Invalid since timestamp") from exc
        rows = await self._market_repo.get_history(
            item_id=item_id,
            location_id=norm_location,
            quality=quality,
            timescale=timescale,
            since=normalized_since,
            limit=limit,
        )
        return MarketHistoryResponse(
            item_id=item_id,
            location_id=norm_location,
            quality=quality,
            timescale=timescale,
            points=[MarketHistoryPoint.model_validate(row) for row in rows],
        )

    async def get_stats(self, *, now: datetime | None = None) -> MarketStatsResponse:
        """Return aggregate platform market and catalog counters."""
        stats = await self._market_repo.get_stats(now=now or datetime.now(UTC))
        return MarketStatsResponse(
            active_orders=stats.active_orders,
            total_orders=stats.total_orders,
            history_buckets=stats.history_buckets,
            catalog_items=stats.catalog_items,
            catalog_locations=stats.catalog_locations,
            latest_order_updated_at=stats.latest_order_updated_at,
            latest_gold_price=stats.latest_gold_price,
            latest_gold_recorded_at=stats.latest_gold_recorded_at,
        )
