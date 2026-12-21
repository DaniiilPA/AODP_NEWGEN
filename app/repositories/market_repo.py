"""PostgreSQL repository for market orders, histories, gold prices, and TTL cleanup."""

from collections.abc import Sequence
from datetime import datetime, timedelta

from sqlalchemy import delete, func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.normalization import NormalizedGoldPrice, NormalizedMarketHistory, NormalizedMarketOrder
from app.db.models.market import GoldPrice, MarketHistory, MarketOrder

DEFAULT_UPSERT_CHUNK_SIZE = 500


class MarketRepository:
    """Idempotent batched UPSERTs and read queries for market data tables."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def ping(self) -> None:
        """Execute a lightweight database connectivity check."""
        await self._session.execute(select(1))

    async def upsert_orders(
        self,
        orders: Sequence[NormalizedMarketOrder],
        *,
        chunk_size: int = DEFAULT_UPSERT_CHUNK_SIZE,
    ) -> list[NormalizedMarketOrder]:
        """Upsert market orders in bounded chunks, deduplicating by ``order_id``."""
        if not orders:
            return []

        # Sort by PK to enforce consistent row-lock ordering and prevent Postgres deadlocks (40P01).
        deduped = sorted({order.order_id: order for order in orders}.values(), key=lambda o: o.order_id)
        for start in range(0, len(deduped), chunk_size):
            batch = deduped[start : start + chunk_size]
            rows = [
                {
                    "order_id": order.order_id,
                    "item_id": order.item_id,
                    "location_id": order.location_id,
                    "quality": order.quality,
                    "auction_type": order.auction_type,
                    "unit_price": order.unit_price,
                    "amount": order.amount,
                    "expires_at": order.expires_at,
                    "source": order.source,
                }
                for order in batch
            ]
            stmt = pg_insert(MarketOrder).values(rows)
            stmt = stmt.on_conflict_do_update(
                index_elements=[MarketOrder.order_id],
                set_={
                    "item_id": stmt.excluded.item_id,
                    "location_id": stmt.excluded.location_id,
                    "quality": stmt.excluded.quality,
                    "auction_type": stmt.excluded.auction_type,
                    "unit_price": stmt.excluded.unit_price,
                    "amount": stmt.excluded.amount,
                    "expires_at": stmt.excluded.expires_at,
                    "source": stmt.excluded.source,
                    "updated_at": func.now(),
                },
            )
            await self._session.execute(stmt)
        await self._session.flush()
        return deduped

    async def upsert_histories(
        self,
        histories: Sequence[NormalizedMarketHistory],
        *,
        chunk_size: int = DEFAULT_UPSERT_CHUNK_SIZE,
    ) -> list[NormalizedMarketHistory]:
        """Upsert history buckets in bounded chunks, deduplicating by composite PK."""
        if not histories:
            return []

        # Sort by composite PK to enforce consistent lock order across concurrent NATS/HTTP writes.
        deduped = sorted(
            {(h.item_id, h.location_id, h.quality, h.timescale, h.bucket_timestamp): h for h in histories}.values(),
            key=lambda h: (h.item_id, h.location_id, h.quality, h.timescale, h.bucket_timestamp),
        )
        for start in range(0, len(deduped), chunk_size):
            batch = deduped[start : start + chunk_size]
            rows = [
                {
                    "item_id": h.item_id,
                    "location_id": h.location_id,
                    "quality": h.quality,
                    "timescale": h.timescale,
                    "bucket_timestamp": h.bucket_timestamp,
                    "item_count": h.item_count,
                    "avg_price": h.avg_price,
                    "source": h.source,
                }
                for h in batch
            ]
            stmt = pg_insert(MarketHistory).values(rows)
            stmt = stmt.on_conflict_do_update(
                index_elements=[
                    MarketHistory.item_id,
                    MarketHistory.location_id,
                    MarketHistory.quality,
                    MarketHistory.timescale,
                    MarketHistory.bucket_timestamp,
                ],
                set_={
                    "item_count": stmt.excluded.item_count,
                    "avg_price": stmt.excluded.avg_price,
                    "source": stmt.excluded.source,
                    "updated_at": func.now(),
                },
            )
            await self._session.execute(stmt)
        await self._session.flush()
        return deduped

    async def upsert_gold_prices(
        self,
        prices: Sequence[NormalizedGoldPrice],
        *,
        chunk_size: int = DEFAULT_UPSERT_CHUNK_SIZE,
    ) -> int:
        """Upsert gold price points in bounded chunks, deduplicating by ``recorded_at``."""
        if not prices:
            return 0

        deduped = sorted({p.recorded_at: p for p in prices}.values(), key=lambda p: p.recorded_at)
        for start in range(0, len(deduped), chunk_size):
            batch = deduped[start : start + chunk_size]
            rows = [{"recorded_at": p.recorded_at, "price": p.price} for p in batch]
            stmt = pg_insert(GoldPrice).values(rows)
            stmt = stmt.on_conflict_do_update(
                index_elements=[GoldPrice.recorded_at],
                set_={"price": stmt.excluded.price},
            )
            await self._session.execute(stmt)
        await self._session.flush()
        return len(deduped)

    async def cleanup_stale_orders(self, *, ttl_hours: int, now: datetime) -> int:
        """Delete market orders that are expired or older than ``ttl_hours``."""
        cutoff = now - timedelta(hours=ttl_hours)
        stmt = delete(MarketOrder).where((MarketOrder.updated_at < cutoff) | (MarketOrder.expires_at <= now))
        result = await self._session.execute(stmt)
        await self._session.flush()
        return int(result.rowcount or 0)  # type: ignore[attr-defined]
