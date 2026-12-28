"""PostgreSQL repository for market orders, histories, gold prices, and TTL cleanup."""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import delete, func, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.normalization import NormalizedGoldPrice, NormalizedMarketHistory, NormalizedMarketOrder
from app.db.models.catalog import Item, Location
from app.db.models.market import GoldPrice, MarketHistory, MarketOrder

DEFAULT_UPSERT_CHUNK_SIZE = 500
DEFAULT_DELETE_BATCH_SIZE = 5000
_RELTUPLES_FAST_THRESHOLD = 10_000


@dataclass(frozen=True, slots=True)
class PruneResult:
    """Result of ``prune_vanished_orders`` distinguishing trusted scans from paginated skips."""

    deleted: int
    trusted: bool


@dataclass(frozen=True, slots=True)
class FastStatusStatsRow:
    """Lightweight stats for interactive Telegram ``/status`` (never scans ``market_histories``)."""

    active_orders: int
    total_orders: int
    latest_order_updated_at: datetime | None
    latest_gold_price: int | None


@dataclass(frozen=True, slots=True)
class TopOfBookRow:
    """Batched top-of-book quote for one ``(item_id, location_id)`` from ``market_orders``."""

    item_id: str
    location_id: str
    buy_price_max: int | None
    sell_price_min: int | None
    latest_updated_at: datetime | None
    buy_updated_at: datetime | None = None
    sell_updated_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class BmOrderbookRow:
    """Single active Black Market buy order row for orderbook depth evaluation."""

    item_id: str
    unit_price: int
    amount: int
    quality: int
    source: str
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class MarketStatsRow:
    """Raw aggregate counters fetched from PostgreSQL for ``/api/v1/market/stats``."""

    active_orders: int
    total_orders: int
    history_buckets: int
    catalog_items: int
    catalog_locations: int
    latest_order_updated_at: datetime | None
    latest_gold_price: int | None
    latest_gold_recorded_at: datetime | None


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
        my_client_priority_minutes: int = 10,
        now: datetime | None = None,
    ) -> list[NormalizedMarketOrder]:
        """Upsert market orders in bounded chunks, protecting fresh ``my_client`` rows."""
        if not orders:
            return []

        ts = now or datetime.now(UTC)
        priority_cutoff = ts - timedelta(minutes=my_client_priority_minutes)

        # Sort by PK to enforce consistent row-lock ordering and prevent Postgres deadlocks (40P01).
        deduped = sorted({order.order_id: order for order in orders}.values(), key=lambda o: o.order_id)
        persisted_ids: set[int] = set()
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
                    "updated_at": ts,
                }
                for order in batch
            ]
            stmt = pg_insert(MarketOrder).values(rows)
            upsert_stmt = stmt.on_conflict_do_update(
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
                    "updated_at": stmt.excluded.updated_at,
                },
                where=(
                    (stmt.excluded.source == "my_client")
                    | (MarketOrder.source != "my_client")
                    | (MarketOrder.updated_at < priority_cutoff)
                    | (stmt.excluded.expires_at > MarketOrder.expires_at)
                    | (
                        (stmt.excluded.expires_at == MarketOrder.expires_at)
                        & (stmt.excluded.amount < MarketOrder.amount)
                    )
                ),
            ).returning(MarketOrder.order_id)
            returned = (await self._session.execute(upsert_stmt)).scalars().all()
            persisted_ids.update(int(oid) for oid in returned)
        await self._session.flush()
        return [order for order in deduped if order.order_id in persisted_ids]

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
                where=(
                    (stmt.excluded.item_count > MarketHistory.item_count)
                    | (
                        (stmt.excluded.item_count == MarketHistory.item_count)
                        & (
                            MarketHistory.avg_price.is_distinct_from(stmt.excluded.avg_price)
                            | ((stmt.excluded.source == "my_client") & (MarketHistory.source != "my_client"))
                        )
                    )
                ),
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

    async def prune_vanished_orders(
        self,
        *,
        item_id: str,
        location_id: str,
        auction_type: str,
        keep_order_ids: Sequence[int],
        observed_qualities: Sequence[int],
        observed_prices: Sequence[int] = (),
        stale_before: datetime,
        now: datetime | None = None,
    ) -> PruneResult:
        """Delete ghost market orders absent from a fresh single-scope ``my_client`` scan.

        Guards against paginated (page 2+) and exact-quality-filter scans wiping live orders
        and emitting false ``verified_scope`` resets (``better_recent >= 10`` within 5m).
        """
        if not keep_order_ids or not observed_qualities:
            return PruneResult(deleted=0, trusted=False)
        qualities = sorted(set(observed_qualities))
        # On SELL ('offer'), Albion's UI quality filter is always minimum-or-higher (e.g. Q1+, Q2+);
        # when >=2 distinct qualities appear in one scan, an exact single-quality filter is NOT active,
        # so any vanished competitor with quality >= min(qualities) can safely be pruned immediately.
        if auction_type == "offer" and len(qualities) >= 2:
            min_q = qualities[0]
            prune_qualities = [q for q in (1, 2, 3, 4, 5) if q >= min_q]
        else:
            prune_qualities = qualities
        if observed_prices:
            best_price = max(observed_prices) if auction_type == "request" else min(observed_prices)
            worst_price = min(observed_prices) if auction_type == "request" else max(observed_prices)
            recent_cutoff = (now or stale_before + timedelta(seconds=15)) - timedelta(minutes=5)
            better_cmp = (
                MarketOrder.unit_price > best_price
                if auction_type == "request"
                else MarketOrder.unit_price < best_price
            )
            better_recent = int(
                (
                    await self._session.execute(
                        select(func.count())
                        .select_from(MarketOrder)
                        .where(
                            MarketOrder.item_id == item_id,
                            MarketOrder.location_id == location_id,
                            MarketOrder.auction_type == auction_type,
                            MarketOrder.quality.in_(prune_qualities),
                            MarketOrder.source == "my_client",
                            MarketOrder.updated_at >= recent_cutoff,
                            better_cmp,
                        )
                    )
                ).scalar_one()
            )
            if better_recent >= 10:
                return PruneResult(deleted=0, trusted=False)
        else:
            worst_price = None

        filters = [
            MarketOrder.item_id == item_id,
            MarketOrder.location_id == location_id,
            MarketOrder.auction_type == auction_type,
            MarketOrder.quality.in_(prune_qualities),
            MarketOrder.order_id.notin_(keep_order_ids),
            MarketOrder.updated_at < stale_before,
        ]
        if len(keep_order_ids) >= 50 and worst_price is not None:
            filters.append(
                MarketOrder.unit_price >= worst_price
                if auction_type == "request"
                else MarketOrder.unit_price <= worst_price
            )
        result = await self._session.execute(delete(MarketOrder).where(*filters))
        await self._session.flush()
        return PruneResult(deleted=int(result.rowcount or 0), trusted=True)  # type: ignore[attr-defined]

    async def cleanup_stale_orders(
        self,
        *,
        ttl_hours: int,
        now: datetime,
        batch_size: int = DEFAULT_DELETE_BATCH_SIZE,
        single_batch: bool = False,
    ) -> int:
        """Delete expired or stale market orders in bounded ``ctid`` chunks."""
        cutoff = now - timedelta(hours=ttl_hours)
        total_deleted = 0
        batches = (
            (
                text(
                    "DELETE FROM market_orders WHERE ctid IN ("
                    "SELECT ctid FROM market_orders WHERE updated_at < :cutoff LIMIT :limit)"
                ),
                {"cutoff": cutoff},
            ),
            (
                text(
                    "DELETE FROM market_orders WHERE ctid IN ("
                    "SELECT ctid FROM market_orders WHERE expires_at <= :now LIMIT :limit)"
                ),
                {"now": now},
            ),
        )
        for stmt, params in batches:
            while True:
                remaining = (batch_size - total_deleted) if single_batch else batch_size
                if remaining <= 0:
                    return total_deleted
                result = await self._session.execute(stmt, {**params, "limit": remaining})
                deleted = int(result.rowcount or 0)  # type: ignore[attr-defined]
                total_deleted += deleted
                await self._session.flush()
                if single_batch or deleted < remaining:
                    break
        return total_deleted

    async def cleanup_stale_histories(
        self,
        *,
        intraday_ttl_days: int,
        daily_ttl_days: int,
        now: datetime,
        batch_size: int = DEFAULT_DELETE_BATCH_SIZE,
        single_batch: bool = False,
    ) -> int:
        """Delete old history buckets in bounded sargable chunks via ``ctid``."""
        intraday_cutoff = now - timedelta(days=intraday_ttl_days)
        daily_cutoff = now - timedelta(days=daily_ttl_days)
        total_deleted = 0

        batches = (
            (
                text(
                    "DELETE FROM market_histories WHERE ctid IN ("
                    "SELECT ctid FROM market_histories "
                    "WHERE timescale IN (0, 2) AND bucket_timestamp < :cutoff LIMIT :limit)"
                ),
                intraday_cutoff,
            ),
            (
                text(
                    "DELETE FROM market_histories WHERE ctid IN ("
                    "SELECT ctid FROM market_histories "
                    "WHERE timescale = 1 AND bucket_timestamp < :cutoff LIMIT :limit)"
                ),
                daily_cutoff,
            ),
            (
                text(
                    "DELETE FROM market_histories WHERE ctid IN ("
                    "SELECT ctid FROM market_histories "
                    "WHERE timescale > 2 AND bucket_timestamp < :cutoff LIMIT :limit)"
                ),
                daily_cutoff,
            ),
        )
        for stmt, cutoff in batches:
            while True:
                remaining = (batch_size - total_deleted) if single_batch else batch_size
                if remaining <= 0:
                    return total_deleted
                result = await self._session.execute(stmt, {"cutoff": cutoff, "limit": remaining})
                deleted = int(result.rowcount or 0)  # type: ignore[attr-defined]
                total_deleted += deleted
                await self._session.flush()
                if single_batch or deleted < remaining:
                    break
        return total_deleted

    async def cleanup_stale_gold_prices(self, *, ttl_days: int, now: datetime) -> int:
        """Delete gold price observations older than ``ttl_days``."""
        cutoff = now - timedelta(days=ttl_days)
        stmt = delete(GoldPrice).where(GoldPrice.recorded_at < cutoff)
        result = await self._session.execute(stmt)
        await self._session.flush()
        return int(result.rowcount or 0)  # type: ignore[attr-defined]

    async def get_competing_orders(
        self,
        *,
        item_id: str,
        location_id: str,
        auction_type: str,
        tracked_quality: int,
        my_price: int,
        exclude_order_ids: Sequence[int],
        now: datetime,
        limit: int = 5,
        freshness_minutes: int | None = None,
    ) -> tuple[list[MarketOrder], int, int]:
        """Return ``(top_orders, total_count, total_amount)`` beating ``my_price``."""
        filters = [
            MarketOrder.item_id == item_id,
            MarketOrder.location_id == location_id,
            MarketOrder.auction_type == auction_type,
            MarketOrder.expires_at > now,
        ]
        if freshness_minutes is not None:
            filters.append(MarketOrder.updated_at >= now - timedelta(minutes=freshness_minutes))
        if exclude_order_ids:
            filters.append(MarketOrder.order_id.notin_(exclude_order_ids))

        if auction_type == "request":
            filters.append(MarketOrder.quality <= tracked_quality)
            filters.append(MarketOrder.unit_price > my_price)
            order_by = (MarketOrder.unit_price.desc(), MarketOrder.order_id.asc())
        else:
            filters.append(MarketOrder.quality >= tracked_quality)
            filters.append(MarketOrder.unit_price < my_price)
            order_by = (MarketOrder.unit_price.asc(), MarketOrder.order_id.asc())

        agg = (
            await self._session.execute(
                select(
                    func.count().label("cnt"),
                    func.coalesce(func.sum(MarketOrder.amount), 0).label("total_amount"),
                ).where(*filters)
            )
        ).one()
        total_count = int(agg.cnt)
        total_amount = int(agg.total_amount)
        if total_count == 0:
            return [], 0, 0

        top_stmt = select(MarketOrder).where(*filters).order_by(*order_by).limit(limit)
        top_rows = list((await self._session.execute(top_stmt)).scalars().all())
        return top_rows, total_count, total_amount

    async def count_recent_orders(self, *, since: datetime) -> int:
        """Count orders updated at or after ``since``."""
        stmt = select(func.count()).select_from(MarketOrder).where(MarketOrder.updated_at >= since)
        return int((await self._session.execute(stmt)).scalar_one())

    async def count_recent_orders_by_source(self, *, since: datetime) -> dict[str, int]:
        """Count orders updated at or after ``since`` grouped by ``source``."""
        stmt = (
            select(MarketOrder.source, func.count()).where(MarketOrder.updated_at >= since).group_by(MarketOrder.source)
        )
        rows = (await self._session.execute(stmt)).all()
        return {str(src): int(cnt) for src, cnt in rows}

    async def get_orderbook(
        self,
        *,
        item_id: str,
        location_id: str,
        now: datetime,
        quality: int | None = None,
        limit: int = 50,
    ) -> tuple[list[MarketOrder], list[MarketOrder]]:
        """Fetch non-expired sell orders (ASC) and buy orders (DESC) for an item/location."""
        base_filters = [
            MarketOrder.item_id == item_id,
            MarketOrder.location_id == location_id,
            MarketOrder.expires_at > now,
        ]
        if quality is not None:
            base_filters.append(MarketOrder.quality == quality)

        sell_stmt = (
            select(MarketOrder)
            .where(*base_filters, MarketOrder.auction_type == "offer")
            .order_by(MarketOrder.unit_price.asc(), MarketOrder.order_id.asc())
            .limit(limit)
        )
        buy_stmt = (
            select(MarketOrder)
            .where(*base_filters, MarketOrder.auction_type == "request")
            .order_by(MarketOrder.unit_price.desc(), MarketOrder.order_id.asc())
            .limit(limit)
        )

        sell_rows = list((await self._session.execute(sell_stmt)).scalars().all())
        buy_rows = list((await self._session.execute(buy_stmt)).scalars().all())
        return sell_rows, buy_rows

    async def get_history(
        self,
        *,
        item_id: str,
        location_id: str,
        quality: int | None = None,
        timescale: int | None = None,
        since: datetime | None = None,
        limit: int = 100,
    ) -> list[MarketHistory]:
        """Fetch market history buckets ordered newest-first."""
        filters = [
            MarketHistory.item_id == item_id,
            MarketHistory.location_id == location_id,
        ]
        if quality is not None:
            filters.append(MarketHistory.quality == quality)
        if timescale is not None:
            filters.append(MarketHistory.timescale == timescale)
        if since is not None:
            filters.append(MarketHistory.bucket_timestamp >= since)

        stmt = (
            select(MarketHistory)
            .where(*filters)
            .order_by(MarketHistory.bucket_timestamp.desc(), MarketHistory.timescale.asc())
            .limit(limit)
        )
        return list((await self._session.execute(stmt)).scalars().all())

    async def _reltuples_estimate(self, table_name: str) -> int:
        stmt = text("SELECT reltuples::bigint FROM pg_class WHERE oid = to_regclass(:tbl)")
        val = (await self._session.execute(stmt, {"tbl": table_name})).scalar_one_or_none()
        return max(int(val or 0), 0)

    async def get_fast_status_stats(self, *, now: datetime) -> FastStatusStatsRow:
        """Fast status metrics for Telegram ``/status`` without scanning ``market_histories``."""
        latest_order_updated_at = (
            await self._session.execute(select(func.max(MarketOrder.updated_at)))
        ).scalar_one_or_none()
        est_orders = await self._reltuples_estimate("market_orders")
        if est_orders >= _RELTUPLES_FAST_THRESHOLD:
            total_orders = est_orders
            active_orders = est_orders
        else:
            order_agg = (
                await self._session.execute(
                    select(
                        func.count().label("total_orders"),
                        func.count().filter(MarketOrder.expires_at > now).label("active_orders"),
                    ).select_from(MarketOrder)
                )
            ).one()
            total_orders = int(order_agg.total_orders)
            active_orders = int(order_agg.active_orders)

        latest_gold = (
            await self._session.execute(select(GoldPrice).order_by(GoldPrice.recorded_at.desc()).limit(1))
        ).scalar_one_or_none()
        return FastStatusStatsRow(
            active_orders=active_orders,
            total_orders=total_orders,
            latest_order_updated_at=latest_order_updated_at,
            latest_gold_price=latest_gold.price if latest_gold is not None else None,
        )

    async def get_stats(self, *, now: datetime) -> MarketStatsRow:
        """Return aggregate row counts using ``pg_class.reltuples`` for large tables."""
        latest_order_updated_at = (
            await self._session.execute(select(func.max(MarketOrder.updated_at)))
        ).scalar_one_or_none()

        est_orders = await self._reltuples_estimate("market_orders")
        if est_orders >= _RELTUPLES_FAST_THRESHOLD:
            total_orders = est_orders
            active_orders = est_orders
        else:
            order_agg = (
                await self._session.execute(
                    select(
                        func.count().label("total_orders"),
                        func.count().filter(MarketOrder.expires_at > now).label("active_orders"),
                    ).select_from(MarketOrder)
                )
            ).one()
            total_orders = int(order_agg.total_orders)
            active_orders = int(order_agg.active_orders)

        est_histories = await self._reltuples_estimate("market_histories")
        if est_histories >= _RELTUPLES_FAST_THRESHOLD:
            history_buckets = est_histories
        else:
            history_buckets = int(
                (await self._session.execute(select(func.count()).select_from(MarketHistory))).scalar_one()
            )

        catalog_items = int((await self._session.execute(select(func.count()).select_from(Item))).scalar_one())
        catalog_locations = int((await self._session.execute(select(func.count()).select_from(Location))).scalar_one())

        latest_gold = (
            await self._session.execute(select(GoldPrice).order_by(GoldPrice.recorded_at.desc()).limit(1))
        ).scalar_one_or_none()

        return MarketStatsRow(
            active_orders=active_orders,
            total_orders=total_orders,
            history_buckets=history_buckets,
            catalog_items=catalog_items,
            catalog_locations=catalog_locations,
            latest_order_updated_at=latest_order_updated_at,
            latest_gold_price=latest_gold.price if latest_gold is not None else None,
            latest_gold_recorded_at=latest_gold.recorded_at if latest_gold is not None else None,
        )

    async def get_top_of_book_batch(
        self,
        *,
        item_ids: Sequence[str],
        location_ids: Sequence[str],
        now: datetime,
        max_age_hours: int | None = 24,
        quality: int | None = None,
    ) -> dict[tuple[str, str], TopOfBookRow]:
        """Fetch top buy/sell prices for many ``(item_id, location_id)`` pairs in batched SQL."""
        unique_items = sorted({item.strip() for item in item_ids if item.strip()})
        unique_locs = sorted({loc.strip() for loc in location_ids if loc.strip()})
        if not unique_items or not unique_locs:
            return {}

        cutoff = now - timedelta(hours=max_age_hours) if max_age_hours is not None else None
        result: dict[tuple[str, str], TopOfBookRow] = {}
        for start in range(0, len(unique_items), DEFAULT_UPSERT_CHUNK_SIZE):
            chunk = unique_items[start : start + DEFAULT_UPSERT_CHUNK_SIZE]
            filters = [
                MarketOrder.item_id.in_(chunk),
                MarketOrder.location_id.in_(unique_locs),
                MarketOrder.expires_at > now,
            ]
            if cutoff is not None:
                filters.append(MarketOrder.updated_at >= cutoff)
            if quality is not None:
                filters.append(MarketOrder.quality == quality)
            stmt = (
                select(
                    MarketOrder.item_id,
                    MarketOrder.location_id,
                    func.max(MarketOrder.unit_price)
                    .filter(MarketOrder.auction_type == "request")
                    .label("buy_price_max"),
                    func.min(MarketOrder.unit_price)
                    .filter(MarketOrder.auction_type == "offer")
                    .label("sell_price_min"),
                    func.max(MarketOrder.updated_at).label("latest_updated_at"),
                    func.max(MarketOrder.updated_at)
                    .filter(MarketOrder.auction_type == "request")
                    .label("buy_updated_at"),
                    func.max(MarketOrder.updated_at)
                    .filter(MarketOrder.auction_type == "offer")
                    .label("sell_updated_at"),
                )
                .where(*filters)
                .group_by(MarketOrder.item_id, MarketOrder.location_id)
            )
            for row in (await self._session.execute(stmt)).all():
                key = (str(row.item_id), str(row.location_id))
                result[key] = TopOfBookRow(
                    item_id=key[0],
                    location_id=key[1],
                    buy_price_max=int(row.buy_price_max) if row.buy_price_max is not None else None,
                    sell_price_min=int(row.sell_price_min) if row.sell_price_min is not None else None,
                    latest_updated_at=row.latest_updated_at,
                    buy_updated_at=row.buy_updated_at,
                    sell_updated_at=row.sell_updated_at,
                )
        return result

    async def get_bm_buy_orderbooks_batch(
        self,
        *,
        item_ids: Sequence[str],
        now: datetime,
        bm_location_id: str = "3003",
        max_age_hours: int = 24,
    ) -> dict[str, list[BmOrderbookRow]]:
        """Fetch live Black Market buy-order ladders (Q1-Q4) for many items in batched SQL."""
        unique_items = sorted({item.strip() for item in item_ids if item.strip()})
        if not unique_items:
            return {}

        cutoff = now - timedelta(hours=max_age_hours)
        grouped: dict[str, list[BmOrderbookRow]] = {}
        for start in range(0, len(unique_items), DEFAULT_UPSERT_CHUNK_SIZE):
            chunk = unique_items[start : start + DEFAULT_UPSERT_CHUNK_SIZE]
            stmt = (
                select(
                    MarketOrder.item_id,
                    MarketOrder.unit_price,
                    MarketOrder.amount,
                    MarketOrder.quality,
                    MarketOrder.source,
                    MarketOrder.updated_at,
                )
                .where(
                    MarketOrder.item_id.in_(chunk),
                    MarketOrder.location_id == bm_location_id,
                    MarketOrder.auction_type == "request",
                    MarketOrder.quality.in_((1, 2, 3, 4)),
                    MarketOrder.expires_at > now,
                    MarketOrder.updated_at >= cutoff,
                )
                .order_by(
                    MarketOrder.item_id.asc(),
                    MarketOrder.unit_price.desc(),
                    MarketOrder.order_id.asc(),
                )
            )
            for row in (await self._session.execute(stmt)).all():
                item_id = str(row.item_id)
                grouped.setdefault(item_id, []).append(
                    BmOrderbookRow(
                        item_id=item_id,
                        unit_price=int(row.unit_price),
                        amount=int(row.amount),
                        quality=int(row.quality),
                        source=str(row.source),
                        updated_at=row.updated_at,
                    )
                )
        return grouped

    async def get_daily_volumes_batch(
        self,
        *,
        item_ids: Sequence[str],
        location_ids: Sequence[str],
        now: datetime,
        days: int = 7,
    ) -> dict[tuple[str, str], int]:
        """Compute average daily sold volume from ``market_histories`` (``timescale=1``, fallback ``timescale=2``).

        Divides by the actual observed day span ``max(1, min(days, span_days))`` so Day-1 VPS
        deployments do not under-report daily volume by up to 7x, and never mixes timescales
        for the same ``(item_id, location_id)`` pair.
        """
        unique_items = sorted({item.strip() for item in item_ids if item.strip()})
        unique_locs = sorted({loc.strip() for loc in location_ids if loc.strip()})
        if not unique_items or not unique_locs or days <= 0:
            return {}

        cutoff = now - timedelta(days=days)
        volumes: dict[tuple[str, str], int] = {}

        async def _query_timescale(target_items: list[str], timescale: int) -> None:
            for start in range(0, len(target_items), DEFAULT_UPSERT_CHUNK_SIZE):
                chunk = target_items[start : start + DEFAULT_UPSERT_CHUNK_SIZE]
                stmt = (
                    select(
                        MarketHistory.item_id,
                        MarketHistory.location_id,
                        func.coalesce(func.sum(MarketHistory.item_count), 0).label("total_count"),
                        func.min(MarketHistory.bucket_timestamp).label("min_bucket"),
                    )
                    .where(
                        MarketHistory.item_id.in_(chunk),
                        MarketHistory.location_id.in_(unique_locs),
                        MarketHistory.quality.in_((1, 2, 3, 4, 5)),
                        MarketHistory.timescale == timescale,
                        MarketHistory.bucket_timestamp >= cutoff,
                    )
                    .group_by(MarketHistory.item_id, MarketHistory.location_id)
                )
                for row in (await self._session.execute(stmt)).all():
                    key = (str(row.item_id), str(row.location_id))
                    if key in volumes:
                        continue
                    total = int(row.total_count)
                    if total > 0:
                        min_bucket = row.min_bucket
                        if min_bucket is not None:
                            span_days = max(
                                1, min(days, int(max(0.0, (now - min_bucket).total_seconds()) // 86400) + 1)
                            )
                        else:
                            span_days = days
                        volumes[key] = max(1, total // span_days)

        await _query_timescale(unique_items, timescale=1)
        missing_items = [item for item in unique_items if any((item, loc) not in volumes for loc in unique_locs)]
        if missing_items:
            await _query_timescale(missing_items, timescale=2)
        return volumes
