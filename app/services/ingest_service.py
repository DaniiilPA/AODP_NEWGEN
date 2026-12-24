"""Ingestion use-cases orchestrating normalization, persistence, and event publishing."""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from app.core.config import settings
from app.core.normalization import (
    MarketSource,
    NormalizedMarketHistory,
    NormalizedMarketOrder,
    normalize_gold_prices,
    normalize_market_histories,
    normalize_market_order,
)
from app.infra.nats_bus import EventBus
from app.repositories.catalog_repo import CatalogRepository
from app.repositories.market_repo import MarketRepository
from app.schemas.aodp import RawGoldPricePayload, RawMarketHistoryPayload, RawMarketOrderPayload
from app.schemas.events import (
    SUBJECT_HISTORY_UPSERTED,
    SUBJECT_ORDER_UPSERTED,
    AuctionType,
    HistoryUpsertedEvent,
    OrderUpsertedEvent,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class VerifiedMarketScope:
    """Single-scope ``my_client`` market scan metadata when pruning was not skipped by pagination."""

    item_id: str
    location_id: str
    auction_type: AuctionType
    observed_qualities: tuple[int, ...]
    pruned_count: int


@dataclass(frozen=True, slots=True)
class IngestStats:
    """Result counters returned by ingestion operations."""

    received: int
    accepted: int
    skipped: int
    verified_scope: VerifiedMarketScope | None = None


class IngestService:
    """Shared ingestion pipeline for both AODP NATS and private HTTP ``-i`` uploads."""

    def __init__(
        self,
        market_repo: MarketRepository,
        catalog_repo: CatalogRepository,
        event_bus: EventBus,
    ) -> None:
        self._market_repo = market_repo
        self._catalog_repo = catalog_repo
        self._event_bus = event_bus

    async def ping_db(self) -> None:
        """Check database connectivity without exposing SQL to API routers."""
        await self._market_repo.ping()

    async def ingest_orders(
        self,
        raw_orders: Sequence[RawMarketOrderPayload],
        *,
        source: MarketSource,
        now: datetime | None = None,
        my_client_priority_minutes: int | None = None,
    ) -> tuple[IngestStats, list[NormalizedMarketOrder]]:
        """Normalize and upsert a batch of market orders, dropping already-expired orders.

        Note: callers managing explicit transactions should call ``publish_orders``
        after ``commit()`` so downstream consumers never observe rolled-back writes.
        """
        ts = now or datetime.now(UTC)
        priority_minutes = (
            my_client_priority_minutes
            if my_client_priority_minutes is not None
            else settings.MY_CLIENT_PRIORITY_MINUTES
        )
        normalized: list[NormalizedMarketOrder] = []
        for raw in raw_orders:
            order = normalize_market_order(
                order_id=raw.Id,
                item_type_id=raw.ItemTypeId,
                location_id=raw.LocationId,
                quality_level=raw.QualityLevel,
                unit_price_silver=raw.UnitPriceSilver,
                amount=raw.Amount,
                auction_type=raw.AuctionType,
                expires=raw.Expires,
                source=source,
            )
            if order is not None and order.expires_at > ts:
                normalized.append(order)

        persisted = await self._market_repo.upsert_orders(
            normalized,
            my_client_priority_minutes=priority_minutes,
            now=ts,
        )
        verified_scope: VerifiedMarketScope | None = None
        if source == "my_client" and normalized and len(raw_orders) == len(normalized):
            scopes = {(o.item_id, o.location_id, o.auction_type) for o in normalized}
            if len(scopes) == 1:
                scope_item, scope_loc, scope_type = next(iter(scopes))
                qualities = tuple(sorted({o.quality for o in normalized}))
                prune_res = await self._market_repo.prune_vanished_orders(
                    item_id=scope_item,
                    location_id=scope_loc,
                    auction_type=scope_type,
                    keep_order_ids=[o.order_id for o in normalized],
                    observed_qualities=qualities,
                    observed_prices=[o.unit_price for o in normalized],
                    stale_before=ts - timedelta(seconds=15),
                    now=ts,
                )
                if prune_res.trusted:
                    verified_scope = VerifiedMarketScope(
                        item_id=scope_item,
                        location_id=scope_loc,
                        auction_type=scope_type,
                        observed_qualities=qualities,
                        pruned_count=prune_res.deleted,
                    )
        stats = IngestStats(
            received=len(raw_orders),
            accepted=len(persisted),
            skipped=len(raw_orders) - len(normalized),
            verified_scope=verified_scope,
        )
        return stats, persisted

    async def publish_orders(
        self,
        orders: Sequence[NormalizedMarketOrder],
        *,
        observed_at: datetime | None = None,
    ) -> None:
        """Publish ``albion.order.upserted`` events for persisted orders."""
        ts = observed_at or datetime.now(UTC)
        for order in orders:
            event = OrderUpsertedEvent(
                order_id=order.order_id,
                item_id=order.item_id,
                location_id=order.location_id,
                quality=order.quality,
                auction_type=order.auction_type,
                unit_price=order.unit_price,
                amount=order.amount,
                source=order.source,
                observed_at=ts,
                expires_at=order.expires_at,
            )
            await self._event_bus.publish(SUBJECT_ORDER_UPSERTED, event)

    async def ingest_histories(
        self,
        raw_histories: Sequence[RawMarketHistoryPayload],
        *,
        source: MarketSource,
        now: datetime | None = None,
        intraday_ttl_days: int | None = None,
        daily_ttl_days: int | None = None,
    ) -> tuple[IngestStats, list[NormalizedMarketHistory]]:
        """Normalize (resolving ``AlbionId`` via catalog), drop past-TTL buckets, and upsert histories."""
        ts = now or datetime.now(UTC)
        intra_days = intraday_ttl_days if intraday_ttl_days is not None else settings.HISTORY_TTL_DAYS_INTRADAY
        daily_days = daily_ttl_days if daily_ttl_days is not None else settings.HISTORY_TTL_DAYS_DAILY
        intraday_cutoff = ts - timedelta(days=intra_days)
        daily_cutoff = ts - timedelta(days=daily_days)

        missing_indices = [
            h.AlbionId
            for h in raw_histories
            if not (h.AlbionIdString and h.AlbionIdString.strip())
            and not isinstance(h.AlbionId, bool)
            and 0 <= h.AlbionId <= 2_147_483_647
        ]
        index_map = (
            await self._catalog_repo.get_unique_names_by_albion_indices(missing_indices) if missing_indices else {}
        )

        normalized: list[NormalizedMarketHistory] = []
        skipped_payloads = 0
        for raw in raw_histories:
            entries = [(e.ItemAmount, e.SilverAmount, e.Timestamp) for e in raw.MarketHistories]
            buckets = normalize_market_histories(
                albion_id=raw.AlbionId,
                albion_id_string=raw.AlbionIdString,
                location_id=raw.LocationId,
                quality_level=raw.QualityLevel,
                entries=entries,
                source=source,
                timescale=raw.Timescale,
                item_id_resolver=index_map.get,
            )
            if not buckets and raw.MarketHistories:
                skipped_payloads += 1
                logger.warning(
                    "Skipped history payload AlbionId=%d (location=%s, quality=%d, timescale=%d, source=%s).",
                    raw.AlbionId,
                    raw.LocationId,
                    raw.QualityLevel,
                    raw.Timescale,
                    source,
                )
                continue
            cutoff = intraday_cutoff if raw.Timescale in (0, 2) else daily_cutoff
            fresh_buckets = [b for b in buckets if b.bucket_timestamp >= cutoff]
            normalized.extend(fresh_buckets)

        persisted = await self._market_repo.upsert_histories(normalized)
        stats = IngestStats(
            received=len(raw_histories),
            accepted=len(persisted),
            skipped=skipped_payloads,
        )
        return stats, persisted

    async def publish_histories(self, histories: Sequence[NormalizedMarketHistory]) -> None:
        """Publish ``albion.history.upserted`` events for persisted history buckets."""
        for bucket in histories:
            event = HistoryUpsertedEvent(
                item_id=bucket.item_id,
                location_id=bucket.location_id,
                quality=bucket.quality,
                timescale=bucket.timescale,
                bucket_timestamp=bucket.bucket_timestamp,
                item_count=bucket.item_count,
                avg_price=bucket.avg_price,
            )
            await self._event_bus.publish(SUBJECT_HISTORY_UPSERTED, event)

    async def ingest_gold_prices(self, raw_payload: RawGoldPricePayload) -> IngestStats:
        """Normalize and upsert gold price observations."""
        prices = raw_payload.Prices or []
        timestamps = raw_payload.Timestamps or []
        normalized = normalize_gold_prices(
            price=raw_payload.Price,
            timestamp=raw_payload.Timestamp,
            prices=prices,
            timestamps=timestamps,
        )
        accepted = await self._market_repo.upsert_gold_prices(normalized)
        total_raw = (1 if raw_payload.Price is not None and raw_payload.Timestamp is not None else 0) + min(
            len(prices), len(timestamps)
        )
        return IngestStats(
            received=total_raw,
            accepted=accepted,
            skipped=max(total_raw - len(normalized), 0),
        )

    async def cleanup_stale_orders(
        self,
        *,
        ttl_hours: int,
        now: datetime | None = None,
        batch_size: int = 5000,
        single_batch: bool = False,
    ) -> int:
        """Delete expired or stale orders older than ``ttl_hours``."""
        return await self._market_repo.cleanup_stale_orders(
            ttl_hours=ttl_hours,
            now=now or datetime.now(UTC),
            batch_size=batch_size,
            single_batch=single_batch,
        )

    async def cleanup_stale_histories(
        self,
        *,
        intraday_ttl_days: int,
        daily_ttl_days: int,
        now: datetime | None = None,
        batch_size: int = 5000,
        single_batch: bool = False,
    ) -> int:
        """Delete old market history buckets in bounded batches."""
        return await self._market_repo.cleanup_stale_histories(
            intraday_ttl_days=intraday_ttl_days,
            daily_ttl_days=daily_ttl_days,
            now=now or datetime.now(UTC),
            batch_size=batch_size,
            single_batch=single_batch,
        )

    async def cleanup_stale_gold_prices(self, *, gold_ttl_days: int, now: datetime | None = None) -> int:
        """Delete gold price observations older than ``gold_ttl_days``."""
        return await self._market_repo.cleanup_stale_gold_prices(
            ttl_days=gold_ttl_days,
            now=now or datetime.now(UTC),
        )

    async def cleanup_daily_retention(
        self,
        *,
        intraday_ttl_days: int,
        daily_ttl_days: int,
        gold_ttl_days: int,
        now: datetime | None = None,
    ) -> tuple[int, int]:
        """Delete old market histories and gold prices; returns ``(histories_deleted, gold_deleted)``."""
        ts = now or datetime.now(UTC)
        histories_deleted = await self._market_repo.cleanup_stale_histories(
            intraday_ttl_days=intraday_ttl_days,
            daily_ttl_days=daily_ttl_days,
            now=ts,
        )
        gold_deleted = await self._market_repo.cleanup_stale_gold_prices(ttl_days=gold_ttl_days, now=ts)
        return histories_deleted, gold_deleted
