"""PostgreSQL repository for tracked orders, competitors, TG alerts, ignores, and heartbeats."""

import logging
import uuid
from collections import defaultdict
from collections.abc import Sequence
from datetime import datetime, timedelta

from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.normalization import NormalizedMarketOrder
from app.db.models.tracking import (
    ClientHeartbeat,
    IgnoredItem,
    TgChatSettings,
    TrackedOrder,
    TrackedOrderAlert,
    TrackedOrderCompetitor,
)
from app.schemas.events import TrackedResolvedEvent
from app.schemas.tracking import AuctionType, TrackedOrderCreate, TrackedOrderUpdate

logger = logging.getLogger(__name__)


def _normalize_character_name(raw: str | None) -> str | None:
    if raw is None:
        return None
    cleaned = raw.strip()
    return cleaned if cleaned else None


class TrackingRepository:
    """Data-access layer for team tracked orders and supporting bot state."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def list_orders(
        self,
        *,
        status: str | None = None,
        auction_type: str | None = None,
        location_id: str | None = None,
        character_name: str | None = None,
    ) -> list[TrackedOrder]:
        """List tracked orders with optional status, side, location, and character filters."""
        stmt = select(TrackedOrder).order_by(TrackedOrder.created_at.desc())
        if status is not None:
            stmt = stmt.where(TrackedOrder.status == status)
        if auction_type is not None:
            stmt = stmt.where(TrackedOrder.auction_type == auction_type)
        if location_id is not None:
            stmt = stmt.where(TrackedOrder.location_id == location_id)
        if character_name is not None:
            stmt = stmt.where(TrackedOrder.character_name == character_name.strip())
        return list((await self._session.execute(stmt)).scalars().all())

    async def list_active_for_cache(self) -> list[TrackedOrder]:
        """Load all ``active`` and ``outbid`` tracked orders for the watcher cache."""
        stmt = select(TrackedOrder).where(TrackedOrder.status.in_(("active", "outbid")))
        return list((await self._session.execute(stmt)).scalars().all())

    async def list_all_own_order_ids(self) -> set[int]:
        """Return all non-null ``my_order_id`` values belonging to active/outbid/ignored/paused team orders."""
        stmt = select(TrackedOrder.my_order_id).where(
            TrackedOrder.my_order_id.is_not(None),
            TrackedOrder.status != "done",
        )
        rows = (await self._session.execute(stmt)).scalars().all()
        return {int(oid) for oid in rows if oid is not None}

    async def count_by_status(self) -> dict[str, int]:
        """Count tracked orders grouped by status."""
        stmt = select(TrackedOrder.status, func.count()).group_by(TrackedOrder.status)
        rows = (await self._session.execute(stmt)).all()
        return {str(status): int(cnt) for status, cnt in rows}

    async def get_by_id(self, tracked_id: uuid.UUID) -> TrackedOrder | None:
        """Fetch a single tracked order by UUID primary key."""
        return await self._session.get(TrackedOrder, tracked_id)

    async def get_by_my_order_id(self, my_order_id: int) -> TrackedOrder | None:
        """Fetch a tracked order by its known Albion ``my_order_id``."""
        result = await self._session.execute(select(TrackedOrder).where(TrackedOrder.my_order_id == my_order_id))
        return result.scalar_one_or_none()

    async def create(self, payload: TrackedOrderCreate, *, location_id: str) -> TrackedOrder:
        """Insert a new manual tracked order."""
        row = TrackedOrder(
            item_id=payload.item_id.strip(),
            location_id=location_id,
            quality=payload.quality,
            auction_type=payload.auction_type,
            my_price=payload.my_price,
            my_amount=payload.my_amount,
            my_order_id=payload.my_order_id,
            character_name=_normalize_character_name(payload.character_name),
            origin="manual",
            status="active",
            outbid_count=0,
        )
        self._session.add(row)
        await self._session.flush()
        await self._session.refresh(row)
        return row

    async def update_order(
        self,
        row: TrackedOrder,
        payload: TrackedOrderUpdate,
        *,
        now: datetime,
    ) -> tuple[TrackedOrder, bool, bool]:
        """Apply partial updates and return ``(row, price_changed, resolved)``."""
        price_changed = payload.my_price is not None and payload.my_price != row.my_price
        old_status = row.status

        if payload.my_price is not None:
            row.my_price = payload.my_price
        if payload.my_amount is not None:
            row.my_amount = payload.my_amount
        if payload.my_order_id is not None:
            row.my_order_id = payload.my_order_id
        if payload.character_name is not None:
            row.character_name = _normalize_character_name(payload.character_name)

        if price_changed:
            row.outbid_count = 0
            row.last_notified_price = None
            row.last_notified_at = None
            if payload.status is None and row.status != "ignored":
                row.status = "active"

        if payload.status is not None:
            row.status = payload.status
            if payload.status in ("active", "ignored", "done", "paused") and old_status == "outbid":
                row.outbid_count = 0
                row.last_notified_price = None
                row.last_notified_at = None

        if payload.clear_mute:
            row.muted_until = None
        elif payload.muted_until is not None:
            row.muted_until = payload.muted_until

        row.updated_at = now
        await self._session.flush()

        should_clear_competitors = price_changed or (
            payload.status in ("active", "ignored", "done", "paused") and old_status == "outbid"
        )
        if should_clear_competitors:
            await self.clear_competitors(row.id)

        resolved = price_changed or (payload.status in ("ignored", "done") and old_status != payload.status)
        await self._session.refresh(row)
        return row, price_changed, resolved

    async def delete_order(self, tracked_id: uuid.UUID) -> bool:
        """Delete a tracked order by UUID (cascading competitors and alert links)."""
        result = await self._session.execute(delete(TrackedOrder).where(TrackedOrder.id == tracked_id))
        await self._session.flush()
        return bool(result.rowcount and result.rowcount > 0)  # type: ignore[attr-defined]

    async def list_competitors_for_tracked_ids(
        self,
        tracked_ids: Sequence[uuid.UUID],
    ) -> dict[uuid.UUID, list[TrackedOrderCompetitor]]:
        """Fetch tracked competitor records grouped by ``tracked_order_id``."""
        if not tracked_ids:
            return {}
        rows = (
            (
                await self._session.execute(
                    select(TrackedOrderCompetitor).where(TrackedOrderCompetitor.tracked_order_id.in_(tracked_ids))
                )
            )
            .scalars()
            .all()
        )
        grouped: dict[uuid.UUID, list[TrackedOrderCompetitor]] = defaultdict(list)
        for row in rows:
            grouped[row.tracked_order_id].append(row)
        return grouped

    async def clear_competitors(self, tracked_id: uuid.UUID) -> None:
        """Remove recorded competing orders for a tracked order after reprice/close."""
        await self._session.execute(
            delete(TrackedOrderCompetitor).where(TrackedOrderCompetitor.tracked_order_id == tracked_id)
        )
        await self._session.flush()

    async def mark_outbid_notified(
        self,
        *,
        tracked_id: uuid.UUID,
        competitor_order_id: int,
        competitor_price: int,
        competitor_amount: int,
        notified_at: datetime,
    ) -> int | None:
        """Record competing order and increment ``outbid_count`` only if order is still active/outbid.

        Updates ``tracked_orders`` BEFORE inserting into FK-constrained ``tracked_order_competitors``
        so concurrent deletions or transitions to ``ignored``/``paused``/``done`` never raise FK
        errors or emit ghost alerts. Returns ``None`` if the row is no longer eligible.
        """
        res = await self._session.execute(
            update(TrackedOrder)
            .where(TrackedOrder.id == tracked_id, TrackedOrder.status.in_(("active", "outbid")))
            .values(
                status="outbid",
                outbid_count=TrackedOrder.outbid_count + 1,
                last_notified_price=competitor_price,
                last_notified_at=notified_at,
                updated_at=notified_at,
            )
            .returning(TrackedOrder.outbid_count)
        )
        new_count = res.scalar_one_or_none()
        if new_count is None:
            return None

        comp_stmt = pg_insert(TrackedOrderCompetitor).values(
            tracked_order_id=tracked_id,
            competitor_order_id=competitor_order_id,
            unit_price=competitor_price,
            amount=competitor_amount,
            first_seen_at=notified_at,
            last_seen_at=notified_at,
        )
        comp_stmt = comp_stmt.on_conflict_do_update(
            index_elements=[
                TrackedOrderCompetitor.tracked_order_id,
                TrackedOrderCompetitor.competitor_order_id,
            ],
            set_={
                "unit_price": comp_stmt.excluded.unit_price,
                "amount": comp_stmt.excluded.amount,
                "last_seen_at": comp_stmt.excluded.last_seen_at,
            },
        )
        await self._session.execute(comp_stmt)
        await self._session.flush()
        return int(new_count)

    async def sync_my_orders(
        self,
        *,
        auction_type: AuctionType,
        orders: Sequence[NormalizedMarketOrder],
        is_full_snapshot: bool,
        now: datetime,
        character_name: str | None = None,
        scope_location_id: str | None = None,
    ) -> tuple[int, int, list[TrackedResolvedEvent]]:
        """Upsert auto-synced own orders scoped by ``(character_name, location_id, auction_type)``.

        - Respects ``status='ignored'`` (never reactivates ignored orders).
        - Respects ``ignored_items`` blacklist (new matching orders start as ``ignored``).
        - When ``is_full_snapshot`` is ``True``, closes only ``auto_sync`` active/outbid
          orders in the matching scope (including empty ``orders == []`` snapshots).
        - Manually created orders (``origin='manual'``) are NEVER auto-closed.
        """
        norm_char = _normalize_character_name(character_name)
        filtered = sorted(
            {o.order_id: o for o in orders if o.auction_type == auction_type}.values(),
            key=lambda o: o.order_id,
        )
        incoming_ids = [o.order_id for o in filtered]
        resolved_events: list[TrackedResolvedEvent] = []

        if filtered:
            ignored_set = await self._get_ignored_pairs_for_orders(filtered)
            existing_rows = (
                (await self._session.execute(select(TrackedOrder).where(TrackedOrder.my_order_id.in_(incoming_ids))))
                .scalars()
                .all()
            )
            existing_by_order_id = {row.my_order_id: row for row in existing_rows if row.my_order_id is not None}

            to_insert: list[dict[str, object]] = []
            repriced_ids: list[uuid.UUID] = []
            for order in filtered:
                is_blacklisted = (order.item_id, order.location_id) in ignored_set or (
                    order.item_id,
                    "",
                ) in ignored_set
                existing = existing_by_order_id.get(order.order_id)
                if existing is not None:
                    price_changed = existing.my_price != order.unit_price
                    existing.item_id = order.item_id
                    existing.location_id = order.location_id
                    existing.quality = order.quality
                    existing.auction_type = order.auction_type
                    existing.my_price = order.unit_price
                    existing.my_amount = order.amount
                    if norm_char is not None:
                        existing.character_name = norm_char
                    # Preserve origin='manual' so full snapshots never auto-close manually created orders.
                    if existing.origin != "manual":
                        existing.origin = "auto_sync"

                    if existing.status == "ignored":
                        existing.updated_at = now
                        continue

                    if existing.status == "paused":
                        if price_changed:
                            existing.outbid_count = 0
                            existing.last_notified_price = None
                            existing.last_notified_at = None
                            repriced_ids.append(existing.id)
                        existing.updated_at = now
                        continue

                    if price_changed:
                        was_outbid = existing.status == "outbid" or existing.outbid_count > 0
                        existing.outbid_count = 0
                        existing.last_notified_price = None
                        existing.last_notified_at = None
                        if existing.status == "done" and is_blacklisted:
                            existing.status = "ignored"
                        else:
                            existing.status = "active"
                        repriced_ids.append(existing.id)
                        if was_outbid:
                            resolved_events.append(
                                TrackedResolvedEvent(
                                    tracked_order_id=existing.id,
                                    reason="repriced",
                                    new_price=order.unit_price,
                                    resolved_at=now,
                                )
                            )
                    elif existing.status == "done":
                        existing.status = "ignored" if is_blacklisted else "active"
                    existing.updated_at = now
                else:
                    to_insert.append(
                        {
                            "id": uuid.uuid4(),
                            "item_id": order.item_id,
                            "location_id": order.location_id,
                            "quality": order.quality,
                            "auction_type": order.auction_type,
                            "my_price": order.unit_price,
                            "my_amount": order.amount,
                            "my_order_id": order.order_id,
                            "character_name": norm_char,
                            "origin": "auto_sync",
                            "status": "ignored" if is_blacklisted else "active",
                            "outbid_count": 0,
                            "created_at": now,
                            "updated_at": now,
                        }
                    )

            if repriced_ids:
                await self._session.execute(
                    delete(TrackedOrderCompetitor).where(TrackedOrderCompetitor.tracked_order_id.in_(repriced_ids))
                )

            if to_insert:
                stmt = pg_insert(TrackedOrder).values(to_insert)
                stmt = stmt.on_conflict_do_nothing(
                    index_elements=[TrackedOrder.my_order_id],
                    index_where=(TrackedOrder.my_order_id.is_not(None)),
                )
                await self._session.execute(stmt)

        closed = 0
        if is_full_snapshot:
            if norm_char is None or scope_location_id is None:
                logger.warning(
                    "Skipping full-snapshot close for auction_type=%s because scope is incomplete "
                    "(character_name=%r, location_id=%r).",
                    auction_type,
                    norm_char,
                    scope_location_id,
                )
            else:
                close_stmt = update(TrackedOrder).where(
                    TrackedOrder.origin == "auto_sync",
                    TrackedOrder.auction_type == auction_type,
                    TrackedOrder.character_name == norm_char,
                    TrackedOrder.location_id == scope_location_id,
                    TrackedOrder.status.in_(("active", "outbid")),
                )
                if incoming_ids:
                    close_stmt = close_stmt.where(TrackedOrder.my_order_id.notin_(incoming_ids))
                close_stmt = close_stmt.values(
                    status="done",
                    outbid_count=0,
                    last_notified_price=None,
                    last_notified_at=None,
                    updated_at=now,
                ).returning(TrackedOrder.id)
                closed_ids = list((await self._session.execute(close_stmt)).scalars().all())
                closed = len(closed_ids)
                if closed_ids:
                    await self._session.execute(
                        delete(TrackedOrderCompetitor).where(TrackedOrderCompetitor.tracked_order_id.in_(closed_ids))
                    )
                    for cid in closed_ids:
                        resolved_events.append(
                            TrackedResolvedEvent(
                                tracked_order_id=cid,
                                reason="closed",
                                new_price=None,
                                resolved_at=now,
                            )
                        )

        await self._session.flush()
        return len(filtered), closed, resolved_events

    async def _get_ignored_pairs_for_orders(
        self,
        orders: Sequence[NormalizedMarketOrder],
    ) -> set[tuple[str, str]]:
        item_ids = list({o.item_id for o in orders})
        if not item_ids:
            return set()
        rows = (await self._session.execute(select(IgnoredItem).where(IgnoredItem.item_id.in_(item_ids)))).scalars()
        return {(row.item_id, row.location_id) for row in rows}

    # --- Ignored items ---

    async def list_ignored_items(self) -> list[IgnoredItem]:
        """List all blacklisted items/locations."""
        stmt = select(IgnoredItem).order_by(IgnoredItem.item_id.asc(), IgnoredItem.location_id.asc())
        return list((await self._session.execute(stmt)).scalars().all())

    async def add_ignored_item(self, *, item_id: str, location_id: str, now: datetime) -> IgnoredItem:
        """Idempotently add an item (or item+location) to ``ignored_items``."""
        stmt = pg_insert(IgnoredItem).values(item_id=item_id, location_id=location_id, created_at=now)
        stmt = stmt.on_conflict_do_nothing(index_elements=[IgnoredItem.item_id, IgnoredItem.location_id])
        await self._session.execute(stmt)
        await self._session.flush()
        row = await self._session.get(IgnoredItem, (item_id, location_id))
        assert row is not None
        return row

    async def remove_ignored_item(self, *, item_id: str, location_id: str) -> bool:
        """Remove an item (or item+location) from ``ignored_items``."""
        result = await self._session.execute(
            delete(IgnoredItem).where(IgnoredItem.item_id == item_id, IgnoredItem.location_id == location_id)
        )
        await self._session.flush()
        return bool(result.rowcount and result.rowcount > 0)  # type: ignore[attr-defined]

    async def is_item_ignored(self, *, item_id: str, location_id: str) -> bool:
        """Check whether an item is blacklisted globally or for ``location_id``."""
        stmt = (
            select(func.count())
            .select_from(IgnoredItem)
            .where(
                IgnoredItem.item_id == item_id,
                or_(IgnoredItem.location_id == "", IgnoredItem.location_id == location_id),
            )
        )
        return int((await self._session.execute(stmt)).scalar_one()) > 0

    # --- Telegram alert card links ---

    async def get_alerts_for_order(self, tracked_id: uuid.UUID) -> list[TrackedOrderAlert]:
        """Return active Telegram alert message references for a tracked order."""
        stmt = (
            select(TrackedOrderAlert)
            .where(TrackedOrderAlert.tracked_order_id == tracked_id)
            .execution_options(populate_existing=True)
        )
        return list((await self._session.execute(stmt)).scalars().all())

    async def upsert_alert(
        self,
        *,
        tracked_id: uuid.UUID,
        chat_id: int,
        message_id: int,
        now: datetime,
    ) -> None:
        """Persist or update the active Telegram ``message_id`` for a tracked order/chat."""
        stmt = pg_insert(TrackedOrderAlert).values(
            tracked_order_id=tracked_id,
            chat_id=chat_id,
            message_id=message_id,
            updated_at=now,
        )
        stmt = stmt.on_conflict_do_update(
            index_elements=[TrackedOrderAlert.tracked_order_id, TrackedOrderAlert.chat_id],
            set_={
                "message_id": stmt.excluded.message_id,
                "updated_at": stmt.excluded.updated_at,
            },
        )
        await self._session.execute(stmt)
        await self._session.flush()

    async def delete_alerts_for_order(self, tracked_id: uuid.UUID) -> None:
        """Remove all stored Telegram alert message references for a tracked order."""
        await self._session.execute(delete(TrackedOrderAlert).where(TrackedOrderAlert.tracked_order_id == tracked_id))
        await self._session.flush()

    # --- Client heartbeats ---

    async def record_heartbeat(self, *, client_label: str, endpoint: str, now: datetime) -> None:
        """Upsert latest ingest activity timestamp and request counter for a client token."""
        stmt = pg_insert(ClientHeartbeat).values(
            client_label=client_label,
            last_endpoint=endpoint,
            last_seen_at=now,
            total_requests=1,
        )
        stmt = stmt.on_conflict_do_update(
            index_elements=[ClientHeartbeat.client_label],
            set_={
                "last_endpoint": stmt.excluded.last_endpoint,
                "last_seen_at": stmt.excluded.last_seen_at,
                "total_requests": ClientHeartbeat.total_requests + 1,
            },
        )
        await self._session.execute(stmt)
        await self._session.flush()

    async def list_heartbeats(self) -> list[ClientHeartbeat]:
        """List all recorded client heartbeats sorted by label."""
        stmt = select(ClientHeartbeat).order_by(ClientHeartbeat.client_label.asc())
        return list((await self._session.execute(stmt)).scalars().all())

    # --- Telegram chat settings ---

    async def is_chat_paused(self, chat_id: int) -> bool:
        """Return whether personal notifications are paused for ``chat_id``."""
        row = await self._session.get(TgChatSettings, chat_id)
        return bool(row.is_paused) if row is not None else False

    async def set_chat_paused(self, *, chat_id: int, is_paused: bool, now: datetime) -> None:
        """Persist personal pause/resume preference for a Telegram chat."""
        stmt = pg_insert(TgChatSettings).values(chat_id=chat_id, is_paused=is_paused, updated_at=now)
        stmt = stmt.on_conflict_do_update(
            index_elements=[TgChatSettings.chat_id],
            set_={"is_paused": stmt.excluded.is_paused, "updated_at": stmt.excluded.updated_at},
        )
        await self._session.execute(stmt)
        await self._session.flush()

    async def list_paused_chat_ids(self) -> set[int]:
        """Return all chat IDs that currently have personal notifications paused."""
        stmt = select(TgChatSettings.chat_id).where(TgChatSettings.is_paused.is_(True))
        return {int(cid) for cid in (await self._session.execute(stmt)).scalars().all()}

    # --- Cleanup ---

    async def cleanup_old_done_orders(self, *, ttl_days: int, now: datetime) -> int:
        """Delete ``done`` tracked orders older than ``ttl_days`` (never touches ``ignored``)."""
        cutoff = now - timedelta(days=ttl_days)
        stmt = delete(TrackedOrder).where(TrackedOrder.status == "done", TrackedOrder.updated_at < cutoff)
        result = await self._session.execute(stmt)
        await self._session.flush()
        return int(result.rowcount or 0)  # type: ignore[attr-defined]
