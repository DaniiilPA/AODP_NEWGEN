"""Tracked-order management and real-time outbid watcher services."""

from __future__ import annotations

import logging
import uuid
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime

from app.core.exceptions import ConflictError, NotFoundError, ValidationError
from app.core.normalization import NormalizedMarketOrder, normalize_location_id, normalize_market_order
from app.core.outbid_rules import CompetitorOrderSnapshot, TrackedOrderSnapshot, evaluate_outbid
from app.infra.nats_bus import EventBus
from app.repositories.tracking_repo import TrackingRepository
from app.schemas.aodp import RawMarketOrderPayload
from app.schemas.events import (
    SUBJECT_ALERT_OUTBID,
    SUBJECT_TRACKED_CHANGED,
    OrderUpsertedEvent,
    OutbidAlertEvent,
    TrackedChangedEvent,
)
from app.schemas.tracking import (
    MyOrdersSyncResponse,
    TrackedOrderCreate,
    TrackedOrderResponse,
    TrackedOrderUpdate,
)

logger = logging.getLogger(__name__)

CacheKey = tuple[str, str, str]  # (item_id, location_id, auction_type)


@dataclass(frozen=True, slots=True)
class PendingCacheUpdate:
    """Deferred cache mutation applied only after DB commit succeeds."""

    key: CacheKey
    snapshots: list[TrackedOrderSnapshot]


class TrackedOrderService:
    """CRUD and ``myorders.ingest`` sync use-cases for user tracked orders."""

    def __init__(self, repo: TrackingRepository, event_bus: EventBus) -> None:
        self._repo = repo
        self._event_bus = event_bus

    async def list_orders(
        self,
        *,
        status: str | None = None,
        auction_type: str | None = None,
        location_id: str | None = None,
    ) -> list[TrackedOrderResponse]:
        """List tracked orders matching optional filters."""
        norm_location: str | None = None
        if location_id is not None:
            norm_location = normalize_location_id(location_id)
            if norm_location is None:
                raise ValidationError("Invalid location_id")
        rows = await self._repo.list_orders(status=status, auction_type=auction_type, location_id=norm_location)
        return [TrackedOrderResponse.model_validate(row) for row in rows]

    async def get_order(self, tracked_id: uuid.UUID) -> TrackedOrderResponse:
        """Fetch a single tracked order or raise ``NotFoundError``."""
        row = await self._repo.get_by_id(tracked_id)
        if row is None:
            raise NotFoundError(f"Tracked order '{tracked_id}' not found")
        return TrackedOrderResponse.model_validate(row)

    async def create_order(self, payload: TrackedOrderCreate) -> TrackedOrderResponse:
        """Validate and create a manual tracked order."""
        norm_location = normalize_location_id(payload.location_id)
        if norm_location is None:
            raise ValidationError("Invalid location_id")
        if payload.my_order_id is not None:
            existing = await self._repo.get_by_my_order_id(payload.my_order_id)
            if existing is not None:
                raise ConflictError(f"Tracked order with my_order_id={payload.my_order_id} already exists")
        row = await self._repo.create(payload, location_id=norm_location)
        return TrackedOrderResponse.model_validate(row)

    async def update_order(
        self,
        tracked_id: uuid.UUID,
        payload: TrackedOrderUpdate,
        *,
        now: datetime | None = None,
    ) -> TrackedOrderResponse:
        """Partially update a tracked order."""
        row = await self._repo.get_by_id(tracked_id)
        if row is None:
            raise NotFoundError(f"Tracked order '{tracked_id}' not found")
        if payload.my_order_id is not None and payload.my_order_id != row.my_order_id:
            existing = await self._repo.get_by_my_order_id(payload.my_order_id)
            if existing is not None:
                raise ConflictError(f"Tracked order with my_order_id={payload.my_order_id} already exists")
        if payload.muted_until is not None:
            muted_utc = (
                payload.muted_until.replace(tzinfo=UTC)
                if payload.muted_until.tzinfo is None
                else payload.muted_until.astimezone(UTC)
            )
            payload = payload.model_copy(update={"muted_until": muted_utc})
        updated = await self._repo.update_order(row, payload, now=now or datetime.now(UTC))
        return TrackedOrderResponse.model_validate(updated)

    async def delete_order(self, tracked_id: uuid.UUID) -> None:
        """Delete a tracked order or raise ``NotFoundError``."""
        deleted = await self._repo.delete_order(tracked_id)
        if not deleted:
            raise NotFoundError(f"Tracked order '{tracked_id}' not found")

    async def sync_my_orders(
        self,
        *,
        auction_type: str,
        raw_orders: Sequence[RawMarketOrderPayload],
        is_full_snapshot: bool,
        now: datetime | None = None,
    ) -> MyOrdersSyncResponse:
        """Normalize ``my_client`` own-order snapshot (``÷ 10_000``) and sync ``tracked_orders``."""
        if auction_type not in ("request", "offer"):
            raise ValidationError("auction_type must be 'request' or 'offer'")

        normalized: list[NormalizedMarketOrder] = []
        skipped = 0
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
                source="my_client",
            )
            if order is None:
                skipped += 1
                continue
            if order.auction_type != auction_type:
                skipped += 1
                logger.warning(
                    "Skipping own order %d with mismatched auction_type=%s (expected %s).",
                    order.order_id,
                    order.auction_type,
                    auction_type,
                )
                continue
            normalized.append(order)

        ts = now or datetime.now(UTC)
        synced, closed = await self._repo.sync_my_orders(
            auction_type=auction_type,  # type: ignore[arg-type]
            orders=normalized,
            is_full_snapshot=is_full_snapshot,
            now=ts,
        )
        return MyOrdersSyncResponse(
            status="ok",
            received=len(raw_orders),
            synced=synced,
            skipped=skipped,
            closed=closed,
        )

    async def notify_changed(self, reason: str, *, now: datetime | None = None) -> None:
        """Publish ``albion.tracked.changed`` so ``order-watcher`` refreshes its cache."""
        event = TrackedChangedEvent(reason=reason, changed_at=now or datetime.now(UTC))
        await self._event_bus.publish(SUBJECT_TRACKED_CHANGED, event)


class OrderWatcherService:
    """In-memory matcher evaluating incoming market orders against tracked orders.

    All DB-mutating operations accept a session-scoped ``TrackingRepository`` so
    long-lived workers never retain closed sessions. Cache mutations are returned
    as ``PendingCacheUpdate`` and must only be applied after ``session.commit()``.
    """

    def __init__(self, event_bus: EventBus) -> None:
        self._event_bus = event_bus
        self._cache: dict[CacheKey, list[TrackedOrderSnapshot]] = defaultdict(list)

    @property
    def cached_count(self) -> int:
        """Return total number of tracked orders currently cached in memory."""
        return sum(len(items) for items in self._cache.values())

    async def reload_cache(self, repo: TrackingRepository) -> int:
        """Reload all ``active`` and ``outbid`` tracked orders from PostgreSQL."""
        rows = await repo.list_active_for_cache()
        rebuilt: dict[CacheKey, list[TrackedOrderSnapshot]] = defaultdict(list)
        for row in rows:
            snapshot = TrackedOrderSnapshot(
                id=row.id,
                item_id=row.item_id,
                location_id=row.location_id,
                quality=row.quality,
                auction_type=row.auction_type,  # type: ignore[arg-type]
                my_price=row.my_price,
                my_order_id=row.my_order_id,
                status=row.status,  # type: ignore[arg-type]
                last_notified_price=row.last_notified_price,
                muted_until=row.muted_until,
            )
            rebuilt[(row.item_id, row.location_id, row.auction_type)].append(snapshot)
        self._cache = rebuilt
        count = self.cached_count
        logger.debug("Reloaded order-watcher cache: %d active/outbid tracked orders.", count)
        return count

    def apply_cache_update(self, update: PendingCacheUpdate | None) -> None:
        """Commit a deferred cache update into memory after the DB transaction commits."""
        if update is not None:
            self._cache[update.key] = update.snapshots

    async def handle_order_upserted(
        self,
        event: OrderUpsertedEvent,
        *,
        repo: TrackingRepository,
        now: datetime | None = None,
    ) -> tuple[list[OutbidAlertEvent], PendingCacheUpdate | None]:
        """Evaluate an incoming ``OrderUpsertedEvent`` and persist outbid state.

        Callers MUST commit the DB transaction before calling ``apply_cache_update``
        and ``publish_alerts`` so rolled-back writes never poison in-memory antispam state.
        """
        key: CacheKey = (event.item_id, event.location_id, event.auction_type)
        candidates = self._cache.get(key)
        if not candidates:
            return [], None

        check_time = now or datetime.now(UTC)
        competitor = CompetitorOrderSnapshot(
            order_id=event.order_id,
            item_id=event.item_id,
            location_id=event.location_id,
            quality=event.quality,
            auction_type=event.auction_type,
            unit_price=event.unit_price,
            amount=event.amount,
            source=event.source,
        )

        alerts: list[OutbidAlertEvent] = []
        updated_candidates: list[TrackedOrderSnapshot] = []
        for tracked in candidates:
            decision = evaluate_outbid(tracked, competitor, now=check_time)
            if not decision.should_alert:
                updated_candidates.append(tracked)
                continue

            await repo.mark_outbid_notified(
                tracked_id=tracked.id,
                competitor_price=competitor.unit_price,
                notified_at=check_time,
            )
            updated_candidates.append(
                TrackedOrderSnapshot(
                    id=tracked.id,
                    item_id=tracked.item_id,
                    location_id=tracked.location_id,
                    quality=tracked.quality,
                    auction_type=tracked.auction_type,
                    my_price=tracked.my_price,
                    my_order_id=tracked.my_order_id,
                    status="outbid",
                    last_notified_price=competitor.unit_price,
                    muted_until=tracked.muted_until,
                )
            )
            alerts.append(
                OutbidAlertEvent(
                    tracked_order_id=tracked.id,
                    item_id=tracked.item_id,
                    location_id=tracked.location_id,
                    quality=competitor.quality,
                    auction_type=competitor.auction_type,
                    my_price=tracked.my_price,
                    competitor_price=competitor.unit_price,
                    competitor_amount=competitor.amount,
                    competitor_order_id=competitor.order_id,
                    diff=decision.diff,
                    source=competitor.source,
                    detected_at=check_time,
                )
            )

        pending = PendingCacheUpdate(key=key, snapshots=updated_candidates) if alerts else None
        return alerts, pending

    async def publish_alerts(self, alerts: Sequence[OutbidAlertEvent]) -> None:
        """Publish persisted outbid alerts to ``albion.alert.outbid``."""
        for alert in alerts:
            await self._event_bus.publish(SUBJECT_ALERT_OUTBID, alert)
