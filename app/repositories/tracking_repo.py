"""PostgreSQL repository for ``tracked_orders`` CRUD, watcher cache, and auto-sync."""

import uuid
from collections.abc import Sequence
from datetime import datetime

from sqlalchemy import delete, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.normalization import NormalizedMarketOrder
from app.db.models.tracking import TrackedOrder
from app.schemas.tracking import AuctionType, TrackedOrderCreate, TrackedOrderUpdate


class TrackingRepository:
    """Data-access layer for user tracked orders."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def list_orders(
        self,
        *,
        status: str | None = None,
        auction_type: str | None = None,
        location_id: str | None = None,
    ) -> list[TrackedOrder]:
        """List tracked orders with optional status, side, and location filters."""
        stmt = select(TrackedOrder).order_by(TrackedOrder.created_at.desc())
        if status is not None:
            stmt = stmt.where(TrackedOrder.status == status)
        if auction_type is not None:
            stmt = stmt.where(TrackedOrder.auction_type == auction_type)
        if location_id is not None:
            stmt = stmt.where(TrackedOrder.location_id == location_id)
        return list((await self._session.execute(stmt)).scalars().all())

    async def list_active_for_cache(self) -> list[TrackedOrder]:
        """Load all ``active`` and ``outbid`` tracked orders for the watcher cache."""
        stmt = select(TrackedOrder).where(TrackedOrder.status.in_(("active", "outbid")))
        return list((await self._session.execute(stmt)).scalars().all())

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
            origin="manual",
            status="active",
        )
        self._session.add(row)
        await self._session.flush()
        await self._session.refresh(row)
        return row

    async def update_order(self, row: TrackedOrder, payload: TrackedOrderUpdate, *, now: datetime) -> TrackedOrder:
        """Apply partial updates to a tracked order.

        Updating ``my_price`` resets ``last_notified_price`` / ``last_notified_at``
        and re-activates the order unless a different explicit ``status`` is supplied.
        """
        price_changed = payload.my_price is not None and payload.my_price != row.my_price
        if payload.my_price is not None:
            row.my_price = payload.my_price
        if payload.my_amount is not None:
            row.my_amount = payload.my_amount
        if payload.my_order_id is not None:
            row.my_order_id = payload.my_order_id

        if price_changed:
            row.last_notified_price = None
            row.last_notified_at = None
            if payload.status is None:
                row.status = "active"

        if payload.status is not None:
            row.status = payload.status

        if payload.clear_mute:
            row.muted_until = None
        elif payload.muted_until is not None:
            row.muted_until = payload.muted_until

        row.updated_at = now
        await self._session.flush()
        await self._session.refresh(row)
        return row

    async def delete_order(self, tracked_id: uuid.UUID) -> bool:
        """Delete a tracked order by UUID, returning whether a row was removed."""
        result = await self._session.execute(delete(TrackedOrder).where(TrackedOrder.id == tracked_id))
        await self._session.flush()
        return bool(result.rowcount and result.rowcount > 0)  # type: ignore[attr-defined]

    async def mark_outbid_notified(
        self,
        *,
        tracked_id: uuid.UUID,
        competitor_price: int,
        notified_at: datetime,
    ) -> None:
        """Persist outbid state and last notified competitor price for antispam."""
        await self._session.execute(
            update(TrackedOrder)
            .where(TrackedOrder.id == tracked_id)
            .values(
                status="outbid",
                last_notified_price=competitor_price,
                last_notified_at=notified_at,
                updated_at=notified_at,
            )
        )
        await self._session.flush()

    async def sync_my_orders(
        self,
        *,
        auction_type: AuctionType,
        orders: Sequence[NormalizedMarketOrder],
        is_full_snapshot: bool,
        now: datetime,
    ) -> tuple[int, int]:
        """Upsert auto-synced own orders by ``my_order_id``.

        When ``is_full_snapshot`` is ``True``, any previously ``auto_sync`` active/outbid
        orders of the same ``auction_type`` absent from the snapshot are marked ``done``.
        Manually created orders (``origin='manual'``) are NEVER auto-closed.
        """
        filtered = sorted(
            {o.order_id: o for o in orders if o.auction_type == auction_type}.values(),
            key=lambda o: o.order_id,
        )
        incoming_ids = [o.order_id for o in filtered]

        if filtered:
            existing_rows = (
                (await self._session.execute(select(TrackedOrder).where(TrackedOrder.my_order_id.in_(incoming_ids))))
                .scalars()
                .all()
            )
            existing_by_order_id = {row.my_order_id: row for row in existing_rows if row.my_order_id is not None}

            to_insert: list[dict[str, object]] = []
            for order in filtered:
                existing = existing_by_order_id.get(order.order_id)
                if existing is not None:
                    price_changed = existing.my_price != order.unit_price
                    existing.item_id = order.item_id
                    existing.location_id = order.location_id
                    existing.quality = order.quality
                    existing.auction_type = order.auction_type
                    existing.my_price = order.unit_price
                    existing.my_amount = order.amount
                    existing.origin = "auto_sync"
                    if price_changed:
                        existing.last_notified_price = None
                        existing.last_notified_at = None
                        existing.status = "active"
                    elif existing.status == "done":
                        existing.status = "active"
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
                            "origin": "auto_sync",
                            "status": "active",
                            "created_at": now,
                            "updated_at": now,
                        }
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
            close_stmt = update(TrackedOrder).where(
                TrackedOrder.origin == "auto_sync",
                TrackedOrder.auction_type == auction_type,
                TrackedOrder.status.in_(("active", "outbid")),
            )
            if incoming_ids:
                close_stmt = close_stmt.where(TrackedOrder.my_order_id.notin_(incoming_ids))
            close_stmt = close_stmt.values(status="done", updated_at=now)
            res = await self._session.execute(close_stmt)
            closed = int(res.rowcount or 0)  # type: ignore[attr-defined]

        await self._session.flush()
        return len(filtered), closed
