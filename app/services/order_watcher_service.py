"""Tracked-order management and real-time outbid watcher services."""

from __future__ import annotations

import logging
import uuid
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime

from app.core.config import settings
from app.core.exceptions import ConflictError, NotFoundError, ValidationError
from app.core.normalization import NormalizedMarketOrder, normalize_location_id, normalize_market_order
from app.core.outbid_rules import CompetitorOrderSnapshot, TrackedOrderSnapshot, evaluate_outbid
from app.db.models.market import MarketOrder
from app.infra.nats_bus import EventBus
from app.repositories.market_repo import MarketRepository
from app.repositories.tracking_repo import TrackingRepository
from app.schemas.aodp import RawMarketOrderPayload
from app.schemas.events import (
    SUBJECT_ALERT_OUTBID,
    SUBJECT_TRACKED_CHANGED,
    SUBJECT_TRACKED_RESOLVED,
    AuctionType,
    CompetingOrderSummary,
    MarketSource,
    OrderUpsertedEvent,
    OutbidAlertEvent,
    ResolvedReason,
    TrackedChangedEvent,
    TrackedResolvedEvent,
)
from app.schemas.tracking import (
    ClientHeartbeatResponse,
    IgnoredItemCreate,
    IgnoredItemResponse,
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
    """CRUD, blacklist, heartbeats, and ``myorders.ingest`` sync use-cases."""

    def __init__(
        self,
        repo: TrackingRepository,
        event_bus: EventBus,
        *,
        market_repo: MarketRepository | None = None,
    ) -> None:
        self._repo = repo
        self._event_bus = event_bus
        self._market_repo = market_repo

    async def list_orders(
        self,
        *,
        status: str | None = None,
        auction_type: str | None = None,
        location_id: str | None = None,
        character_name: str | None = None,
    ) -> list[TrackedOrderResponse]:
        """List tracked orders matching optional filters."""
        norm_location: str | None = None
        if location_id is not None:
            norm_location = normalize_location_id(location_id)
            if norm_location is None:
                raise ValidationError("Invalid location_id")
        rows = await self._repo.list_orders(
            status=status,
            auction_type=auction_type,
            location_id=norm_location,
            character_name=character_name,
        )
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
    ) -> tuple[TrackedOrderResponse, TrackedResolvedEvent | None]:
        """Partially update a tracked order and return an optional resolved event."""
        row = await self._repo.get_by_id(tracked_id)
        if row is None:
            raise NotFoundError(f"Tracked order '{tracked_id}' not found")
        if payload.my_order_id is not None and payload.my_order_id != row.my_order_id:
            existing = await self._repo.get_by_my_order_id(payload.my_order_id)
            if existing is not None:
                raise ConflictError(f"Tracked order with my_order_id={payload.my_order_id} already exists")
        if payload.muted_until is not None:
            try:
                muted_utc = (
                    payload.muted_until.replace(tzinfo=UTC)
                    if payload.muted_until.tzinfo is None
                    else payload.muted_until.astimezone(UTC)
                )
            except OverflowError as exc:
                raise ValidationError("Invalid muted_until timestamp") from exc
            payload = payload.model_copy(update={"muted_until": muted_utc})

        ts = now or datetime.now(UTC)
        updated, price_changed, resolved = await self._repo.update_order(row, payload, now=ts)
        resolved_event: TrackedResolvedEvent | None = None
        if resolved:
            reason: ResolvedReason
            if updated.status == "ignored":
                reason = "ignored"
            elif updated.status in ("done", "paused"):
                reason = "closed"
            else:
                reason = "repriced"
            resolved_event = TrackedResolvedEvent(
                tracked_order_id=updated.id,
                reason=reason,
                new_price=updated.my_price if price_changed else None,
                resolved_at=ts,
            )
        return TrackedOrderResponse.model_validate(updated), resolved_event

    async def delete_order(
        self,
        tracked_id: uuid.UUID,
        *,
        now: datetime | None = None,
    ) -> TrackedResolvedEvent:
        """Delete a tracked order or raise ``NotFoundError``."""
        deleted, alert_targets = await self._repo.delete_order(tracked_id)
        if not deleted:
            raise NotFoundError(f"Tracked order '{tracked_id}' not found")
        return TrackedResolvedEvent(
            tracked_order_id=tracked_id,
            reason="deleted",
            new_price=None,
            resolved_at=now or datetime.now(UTC),
            alert_targets=alert_targets,
        )

    async def sync_my_orders(
        self,
        *,
        auction_type: str,
        raw_orders: Sequence[RawMarketOrderPayload],
        is_full_snapshot: bool,
        character_name: str | None = None,
        location_id: str | int | None = None,
        now: datetime | None = None,
    ) -> tuple[MyOrdersSyncResponse, list[TrackedResolvedEvent]]:
        """Normalize ``my_client`` own-order snapshot (``÷ 10_000``) and sync ``tracked_orders``."""
        if auction_type not in ("request", "offer"):
            raise ValidationError("auction_type must be 'request' or 'offer'")

        scope_location_id: str | None = None
        if location_id is not None:
            scope_location_id = normalize_location_id(location_id)
            if scope_location_id is None:
                raise ValidationError("Invalid LocationId in myorders snapshot")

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
            if scope_location_id is not None and order.location_id != scope_location_id:
                skipped += 1
                logger.warning(
                    "Skipping own order %d with mismatched location_id=%s (expected %s).",
                    order.order_id,
                    order.location_id,
                    scope_location_id,
                )
                continue
            normalized.append(order)

        effective_full_snapshot = is_full_snapshot
        if is_full_snapshot and skipped > 0:
            effective_full_snapshot = False
            logger.warning(
                "Skipping full-snapshot close for auction_type=%s because %d order(s) failed validation.",
                auction_type,
                skipped,
            )

        ts = now or datetime.now(UTC)
        synced, closed, resolved_events, repo_snapshot_applied = await self._repo.sync_my_orders(
            auction_type=auction_type,  # type: ignore[arg-type]
            orders=normalized,
            is_full_snapshot=effective_full_snapshot,
            now=ts,
            character_name=character_name,
            scope_location_id=scope_location_id,
        )
        snapshot_applied = repo_snapshot_applied and effective_full_snapshot if is_full_snapshot else True
        return (
            MyOrdersSyncResponse(
                status="ok",
                received=len(raw_orders),
                synced=synced,
                skipped=skipped,
                closed=closed,
                snapshot_applied=snapshot_applied,
            ),
            resolved_events,
        )

    async def resolve_cleared_outbids(
        self,
        *,
        item_id: str,
        location_id: str,
        auction_type: AuctionType,
        observed_qualities: Sequence[int],
        now: datetime | None = None,
        market_repo: MarketRepository | None = None,
    ) -> list[TrackedResolvedEvent]:
        """Reset ``outbid`` orders to ``active`` when a trusted market scan leaves zero live competitors.

        Trade-off: checks fresh cross-quality competitors already present in ``market_orders``
        (``<= quality`` for buy, ``>= quality`` for sell); if a lower/higher-quality competitor
        aged past ``COMPETITOR_FRESHNESS_MINUTES`` and was excluded from a quality-filtered scan,
        it will not block reset.
        """
        effective_market_repo = market_repo or self._market_repo
        if effective_market_repo is None or not observed_qualities:
            return []

        candidates = await self._repo.list_outbid_for_scope_for_update(
            item_id=item_id,
            location_id=location_id,
            auction_type=auction_type,
            qualities=observed_qualities,
        )
        if not candidates:
            return []

        ts = now or datetime.now(UTC)
        own_ids = await self._repo.list_all_own_order_ids(recent_done_hours=settings.ORDER_TTL_HOURS, now=ts)
        cleared_rows = []
        for row in candidates:
            exclude_ids = list(own_ids | ({row.my_order_id} if row.my_order_id is not None else set()))
            _, total_count, _ = await effective_market_repo.get_competing_orders(
                item_id=row.item_id,
                location_id=row.location_id,
                auction_type=row.auction_type,
                tracked_quality=row.quality,
                my_price=row.my_price,
                exclude_order_ids=exclude_ids,
                now=ts,
                limit=1,
                freshness_minutes=settings.COMPETITOR_FRESHNESS_MINUTES,
            )
            if total_count == 0:
                cleared_rows.append(row)

        if not cleared_rows:
            return []
        return await self._repo.reset_outbid_orders_to_active(cleared_rows, now=ts)

    async def dismiss_outbid_alert(
        self,
        tracked_id: uuid.UUID,
        *,
        now: datetime | None = None,
        market_repo: MarketRepository | None = None,
    ) -> TrackedResolvedEvent:
        """Mark an ``outbid`` order's alert card dismissed and snapshot all current competitors."""
        row = await self._repo.get_by_id(tracked_id)
        if row is None:
            raise NotFoundError(f"Tracked order '{tracked_id}' not found")
        if row.status != "outbid":
            raise ConflictError(f"Tracked order '{tracked_id}' is not in 'outbid' status")
        ts = now or datetime.now(UTC)
        extra_competitors: list[tuple[int, int, int]] = []
        effective_market_repo = market_repo or self._market_repo
        if effective_market_repo is not None:
            own_ids = await self._repo.list_all_own_order_ids(recent_done_hours=settings.ORDER_TTL_HOURS, now=ts)
            exclude_ids = list(own_ids | ({row.my_order_id} if row.my_order_id is not None else set()))
            top_rows, _, _ = await effective_market_repo.get_competing_orders(
                item_id=row.item_id,
                location_id=row.location_id,
                auction_type=row.auction_type,
                tracked_quality=row.quality,
                my_price=row.my_price,
                exclude_order_ids=exclude_ids,
                now=ts,
                limit=50,
                freshness_minutes=settings.COMPETITOR_FRESHNESS_MINUTES,
            )
            extra_competitors = [(r.order_id, r.unit_price, r.amount) for r in top_rows]
        return await self._repo.dismiss_outbid_alert(row, extra_competitors=extra_competitors, now=ts)

    # --- Ignored items ---

    async def list_ignored_items(self) -> list[IgnoredItemResponse]:
        """List all blacklisted items/locations."""
        rows = await self._repo.list_ignored_items()
        return [IgnoredItemResponse.model_validate(row) for row in rows]

    async def add_ignored_item(
        self,
        payload: IgnoredItemCreate,
        *,
        now: datetime | None = None,
    ) -> tuple[IgnoredItemResponse, list[TrackedResolvedEvent]]:
        """Add an item (or item+location) to ``ignored_items`` and cascade-ignore matching active orders."""
        ts = now or datetime.now(UTC)
        item_id = payload.item_id.strip()
        loc = ""
        if payload.location_id.strip():
            norm_loc = normalize_location_id(payload.location_id)
            if norm_loc is None:
                raise ValidationError("Invalid location_id")
            loc = norm_loc
        row = await self._repo.add_ignored_item(item_id=item_id, location_id=loc, now=ts)
        resolved_events = await self._repo.ignore_orders_for_item(item_id=item_id, location_id=loc, now=ts)
        return IgnoredItemResponse.model_validate(row), resolved_events

    async def remove_ignored_item(
        self,
        *,
        item_id: str,
        location_id: str = "",
        now: datetime | None = None,
    ) -> int:
        """Remove an item (or item+location) from ``ignored_items`` and reactivate uncovered orders."""
        loc = ""
        if location_id.strip():
            norm_loc = normalize_location_id(location_id)
            if norm_loc is None:
                raise ValidationError("Invalid location_id")
            loc = norm_loc
        removed = await self._repo.remove_ignored_item(item_id=item_id.strip(), location_id=loc)
        if not removed:
            raise NotFoundError(f"Ignored item '{item_id}' (location='{loc}') not found")
        return await self._repo.reactivate_ignored_orders_for_item(
            item_id=item_id.strip(),
            location_id=loc,
            now=now or datetime.now(UTC),
        )

    # --- Heartbeats & bus publishing ---

    async def record_client_heartbeat(
        self,
        *,
        client_label: str,
        endpoint: str,
        now: datetime | None = None,
    ) -> None:
        """Record client ingest activity timestamp for ``/status``."""
        await self._repo.record_heartbeat(client_label=client_label, endpoint=endpoint, now=now or datetime.now(UTC))

    async def list_client_heartbeats(self) -> list[ClientHeartbeatResponse]:
        """Return latest heartbeat entries for all configured ingest clients."""
        rows = await self._repo.list_heartbeats()
        return [ClientHeartbeatResponse.model_validate(row) for row in rows]

    async def notify_changed(self, reason: str, *, now: datetime | None = None) -> None:
        """Publish ``albion.tracked.changed`` so ``order-watcher`` refreshes its cache."""
        event = TrackedChangedEvent(reason=reason, changed_at=now or datetime.now(UTC))
        await self._event_bus.publish(SUBJECT_TRACKED_CHANGED, event)

    async def notify_resolved(self, events: Sequence[TrackedResolvedEvent]) -> None:
        """Publish ``albion.tracked.resolved`` events so ``tg-notifier`` closes alert cards."""
        for event in events:
            await self._event_bus.publish(SUBJECT_TRACKED_RESOLVED, event)


class OrderWatcherService:
    """In-memory matcher evaluating incoming market orders against team tracked orders.

    All DB-mutating operations accept a session-scoped ``TrackingRepository`` so
    long-lived workers never retain closed sessions. Cache mutations are returned
    as ``PendingCacheUpdate`` and must only be applied after ``session.commit()``.
    """

    def __init__(
        self,
        event_bus: EventBus,
        *,
        competitor_freshness_minutes: int | None = None,
    ) -> None:
        self._event_bus = event_bus
        self._competitor_freshness_minutes = (
            competitor_freshness_minutes
            if competitor_freshness_minutes is not None
            else settings.COMPETITOR_FRESHNESS_MINUTES
        )
        self._cache: dict[CacheKey, list[TrackedOrderSnapshot]] = defaultdict(list)
        self._own_order_ids: frozenset[int] = frozenset()

    @property
    def cached_count(self) -> int:
        """Return total number of tracked orders currently cached in memory."""
        return sum(len(items) for items in self._cache.values())

    async def reload_cache(self, repo: TrackingRepository) -> int:
        """Reload all ``active``/``outbid`` orders, their competitors, and team ``own_order_ids``."""
        rows = await repo.list_active_for_cache()
        own_ids = await repo.list_all_own_order_ids(recent_done_hours=settings.ORDER_TTL_HOURS)
        competitors_by_id = await repo.list_competitors_for_tracked_ids([row.id for row in rows])

        rebuilt: dict[CacheKey, list[TrackedOrderSnapshot]] = defaultdict(list)
        for row in rows:
            seen_pairs = tuple(sorted((c.competitor_order_id, c.unit_price) for c in competitors_by_id.get(row.id, [])))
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
                character_name=row.character_name,
                outbid_count=row.outbid_count,
                seen_competitors=seen_pairs,
            )
            rebuilt[(row.item_id, row.location_id, row.auction_type)].append(snapshot)
        self._cache = rebuilt
        self._own_order_ids = frozenset(own_ids)
        count = self.cached_count
        logger.debug(
            "Reloaded order-watcher cache: %d tracked orders, %d own order IDs.",
            count,
            len(self._own_order_ids),
        )
        return count

    def apply_cache_update(self, update: PendingCacheUpdate | None) -> None:
        """Commit a deferred cache update into memory after the DB transaction commits."""
        if update is not None:
            if update.snapshots:
                self._cache[update.key] = update.snapshots
            else:
                self._cache.pop(update.key, None)

    async def handle_order_upserted(
        self,
        event: OrderUpsertedEvent,
        *,
        repo: TrackingRepository,
        market_repo: MarketRepository | None = None,
        now: datetime | None = None,
    ) -> tuple[list[OutbidAlertEvent], PendingCacheUpdate | None]:
        """Evaluate an incoming ``OrderUpsertedEvent`` and persist repeat-outbid state.

        Callers MUST commit the DB transaction before calling ``apply_cache_update``
        and ``publish_alerts`` so rolled-back writes never poison in-memory antispam state.
        """
        key: CacheKey = (event.item_id, event.location_id, event.auction_type)
        candidates = self._cache.get(key)
        if not candidates:
            return [], None

        check_time = now or datetime.now(UTC)
        if event.expires_at is not None and event.expires_at <= check_time:
            return [], None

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
        cache_dirty = False
        for tracked in candidates:
            decision = evaluate_outbid(
                tracked,
                competitor,
                now=check_time,
                own_order_ids=self._own_order_ids,
            )
            if not decision.should_alert:
                updated_candidates.append(tracked)
                continue

            # Guard against async ordering races where myorders.ingest committed after cache load.
            if await repo.get_by_my_order_id(competitor.order_id) is not None:
                self._own_order_ids = self._own_order_ids | frozenset({competitor.order_id})
                updated_candidates.append(tracked)
                continue

            top_summaries: list[CompetingOrderSummary] = []
            total_count = 1
            total_amount = competitor.amount
            best_competitor_price = competitor.unit_price
            best_competitor_amount = competitor.amount
            best_competitor_order_id = competitor.order_id
            best_diff = decision.diff
            db_best_price: int | None = None

            if market_repo is not None:
                exclude_ids = list(self._own_order_ids | ({tracked.my_order_id} if tracked.my_order_id else set()))
                top_rows, db_count, db_amount = await market_repo.get_competing_orders(
                    item_id=tracked.item_id,
                    location_id=tracked.location_id,
                    auction_type=tracked.auction_type,
                    tracked_quality=tracked.quality,
                    my_price=tracked.my_price,
                    exclude_order_ids=exclude_ids,
                    now=check_time,
                    limit=5,
                    freshness_minutes=self._competitor_freshness_minutes,
                )
                if db_count > 0 and top_rows:
                    total_count = db_count
                    total_amount = db_amount
                    for row in top_rows:
                        row_diff = (
                            (row.unit_price - tracked.my_price)
                            if tracked.auction_type == "request"
                            else (tracked.my_price - row.unit_price)
                        )
                        top_summaries.append(
                            CompetingOrderSummary(
                                order_id=row.order_id,
                                unit_price=row.unit_price,
                                amount=row.amount,
                                quality=row.quality,
                                diff=max(row_diff, 1),
                                updated_at=row.updated_at,
                            )
                        )
                    best_competitor_price = top_summaries[0].unit_price
                    best_competitor_amount = top_summaries[0].amount
                    best_competitor_order_id = top_summaries[0].order_id
                    best_diff = top_summaries[0].diff
                    db_best_price = best_competitor_price

            extra_competitors = [(s.order_id, s.unit_price, s.amount) for s in top_summaries]
            new_outbid_count = await repo.mark_outbid_notified(
                tracked_id=tracked.id,
                competitor_order_id=competitor.order_id,
                competitor_price=competitor.unit_price,
                competitor_amount=competitor.amount,
                notified_at=check_time,
                expected_my_price=tracked.my_price,
                auction_type=tracked.auction_type,
                best_price=db_best_price,
                extra_competitors=extra_competitors,
            )
            if new_outbid_count is None:
                # Order was concurrently deleted, repriced, or transitioned out of active/outbid; evict from cache.
                cache_dirty = True
                continue

            cache_dirty = True
            seen_map = dict(tracked.seen_competitors)
            seen_map[competitor.order_id] = competitor.unit_price
            for summary in top_summaries:
                seen_map[summary.order_id] = summary.unit_price
            new_seen = tuple(sorted(seen_map.items()))
            next_last_price = (
                db_best_price
                if db_best_price is not None
                else (
                    max(tracked.last_notified_price or competitor.unit_price, competitor.unit_price)
                    if tracked.auction_type == "request"
                    else min(tracked.last_notified_price or competitor.unit_price, competitor.unit_price)
                )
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
                    last_notified_price=next_last_price,
                    muted_until=tracked.muted_until,
                    character_name=tracked.character_name,
                    outbid_count=new_outbid_count,
                    seen_competitors=new_seen,
                )
            )

            if not top_summaries:
                top_summaries = [
                    CompetingOrderSummary(
                        order_id=competitor.order_id,
                        unit_price=competitor.unit_price,
                        amount=competitor.amount,
                        quality=competitor.quality,
                        diff=decision.diff,
                        updated_at=event.observed_at,
                    )
                ]

            alerts.append(
                OutbidAlertEvent(
                    tracked_order_id=tracked.id,
                    item_id=tracked.item_id,
                    location_id=tracked.location_id,
                    quality=tracked.quality,
                    auction_type=tracked.auction_type,
                    character_name=tracked.character_name,
                    my_price=tracked.my_price,
                    competitor_price=best_competitor_price,
                    competitor_amount=best_competitor_amount,
                    competitor_order_id=best_competitor_order_id,
                    diff=best_diff,
                    outbid_count=new_outbid_count,
                    total_competitors_count=total_count,
                    total_competitors_amount=total_amount,
                    competitors=top_summaries,
                    source=competitor.source,
                    detected_at=check_time,
                )
            )

        pending = PendingCacheUpdate(key=key, snapshots=updated_candidates) if cache_dirty else None
        return alerts, pending

    async def recheck_active_orders_against_market(
        self,
        *,
        repo: TrackingRepository,
        market_repo: MarketRepository,
        now: datetime | None = None,
    ) -> tuple[list[OutbidAlertEvent], list[PendingCacheUpdate]]:
        """Check all ``active`` cached orders against fresh ``market_orders`` and emit alerts."""
        check_time = now or datetime.now(UTC)
        alerts: list[OutbidAlertEvent] = []
        pending_updates: list[PendingCacheUpdate] = []

        for key, candidates in list(self._cache.items()):
            if not any(t.status == "active" for t in candidates):
                continue

            updated_candidates: list[TrackedOrderSnapshot] = []
            cache_dirty = False
            for tracked in candidates:
                if tracked.status != "active":
                    updated_candidates.append(tracked)
                    continue
                if tracked.muted_until is not None and check_time < tracked.muted_until:
                    updated_candidates.append(tracked)
                    continue

                top_rows: list[MarketOrder] = []
                db_count = 0
                db_amount = 0
                for _ in range(5):
                    exclude_ids = list(self._own_order_ids | ({tracked.my_order_id} if tracked.my_order_id else set()))
                    top_rows, db_count, db_amount = await market_repo.get_competing_orders(
                        item_id=tracked.item_id,
                        location_id=tracked.location_id,
                        auction_type=tracked.auction_type,
                        tracked_quality=tracked.quality,
                        my_price=tracked.my_price,
                        exclude_order_ids=exclude_ids,
                        now=check_time,
                        limit=5,
                        freshness_minutes=self._competitor_freshness_minutes,
                    )
                    if db_count == 0 or not top_rows:
                        break
                    if await repo.get_by_my_order_id(top_rows[0].order_id) is None:
                        break
                    self._own_order_ids = self._own_order_ids | frozenset({top_rows[0].order_id})
                    top_rows = []
                if db_count == 0 or not top_rows:
                    updated_candidates.append(tracked)
                    continue

                top = top_rows[0]

                source_literal: MarketSource = "my_client" if top.source == "my_client" else "aodp_nats"
                competitor = CompetitorOrderSnapshot(
                    order_id=top.order_id,
                    item_id=top.item_id,
                    location_id=top.location_id,
                    quality=top.quality,
                    auction_type=tracked.auction_type,
                    unit_price=top.unit_price,
                    amount=top.amount,
                    source=source_literal,
                )
                decision = evaluate_outbid(
                    tracked,
                    competitor,
                    now=check_time,
                    own_order_ids=self._own_order_ids,
                )
                if not decision.should_alert:
                    updated_candidates.append(tracked)
                    continue

                top_summaries: list[CompetingOrderSummary] = []
                for row in top_rows:
                    row_diff = (
                        (row.unit_price - tracked.my_price)
                        if tracked.auction_type == "request"
                        else (tracked.my_price - row.unit_price)
                    )
                    top_summaries.append(
                        CompetingOrderSummary(
                            order_id=row.order_id,
                            unit_price=row.unit_price,
                            amount=row.amount,
                            quality=row.quality,
                            diff=max(row_diff, 1),
                            updated_at=row.updated_at,
                        )
                    )
                best_competitor_price = top_summaries[0].unit_price
                best_competitor_amount = top_summaries[0].amount
                best_competitor_order_id = top_summaries[0].order_id
                best_diff = top_summaries[0].diff

                extra_competitors = [(s.order_id, s.unit_price, s.amount) for s in top_summaries]
                new_outbid_count = await repo.mark_outbid_notified(
                    tracked_id=tracked.id,
                    competitor_order_id=top.order_id,
                    competitor_price=top.unit_price,
                    competitor_amount=top.amount,
                    notified_at=check_time,
                    expected_my_price=tracked.my_price,
                    auction_type=tracked.auction_type,
                    best_price=best_competitor_price,
                    extra_competitors=extra_competitors,
                )
                if new_outbid_count is None:
                    cache_dirty = True
                    continue

                cache_dirty = True
                seen_map = dict(tracked.seen_competitors)
                seen_map[top.order_id] = top.unit_price
                for summary in top_summaries:
                    seen_map[summary.order_id] = summary.unit_price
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
                        last_notified_price=best_competitor_price,
                        muted_until=tracked.muted_until,
                        character_name=tracked.character_name,
                        outbid_count=new_outbid_count,
                        seen_competitors=tuple(sorted(seen_map.items())),
                    )
                )
                alerts.append(
                    OutbidAlertEvent(
                        tracked_order_id=tracked.id,
                        item_id=tracked.item_id,
                        location_id=tracked.location_id,
                        quality=tracked.quality,
                        auction_type=tracked.auction_type,
                        character_name=tracked.character_name,
                        my_price=tracked.my_price,
                        competitor_price=best_competitor_price,
                        competitor_amount=best_competitor_amount,
                        competitor_order_id=best_competitor_order_id,
                        diff=best_diff,
                        outbid_count=new_outbid_count,
                        total_competitors_count=db_count,
                        total_competitors_amount=db_amount,
                        competitors=top_summaries,
                        source=source_literal,
                        detected_at=check_time,
                    )
                )

            if cache_dirty:
                pending_updates.append(PendingCacheUpdate(key=key, snapshots=updated_candidates))

        return alerts, pending_updates

    async def publish_alerts(self, alerts: Sequence[OutbidAlertEvent]) -> None:
        """Publish persisted outbid alerts to ``albion.alert.outbid``."""
        for alert in alerts:
            await self._event_bus.publish(SUBJECT_ALERT_OUTBID, alert)
