"""CRUD API endpoints for user tracked orders."""

import uuid

from fastapi import APIRouter, Depends, Query, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies import get_tracked_order_service
from app.db.session import get_db_session
from app.schemas.tracking import (
    AuctionType,
    TrackedOrderCreate,
    TrackedOrderResponse,
    TrackedOrderUpdate,
    TrackedStatus,
)
from app.services.order_watcher_service import TrackedOrderService

router = APIRouter(prefix="/api/v1/tracked-orders", tags=["tracked-orders"])


@router.get("", response_model=list[TrackedOrderResponse])
async def list_tracked_orders(
    status_filter: TrackedStatus | None = Query(default=None, alias="status"),
    auction_type: AuctionType | None = Query(default=None),
    location_id: str | None = Query(default=None),
    service: TrackedOrderService = Depends(get_tracked_order_service),
) -> list[TrackedOrderResponse]:
    """List tracked orders with optional status, side, and location filters."""
    return await service.list_orders(
        status=status_filter,
        auction_type=auction_type,
        location_id=location_id,
    )


@router.post("", response_model=TrackedOrderResponse, status_code=status.HTTP_201_CREATED)
async def create_tracked_order(
    payload: TrackedOrderCreate,
    session: AsyncSession = Depends(get_db_session),
    service: TrackedOrderService = Depends(get_tracked_order_service),
) -> TrackedOrderResponse:
    """Create a manually tracked order and notify ``order-watcher``."""
    created = await service.create_order(payload)
    await session.commit()
    await service.notify_changed("created")
    return created


@router.get("/{tracked_id}", response_model=TrackedOrderResponse)
async def get_tracked_order(
    tracked_id: uuid.UUID,
    service: TrackedOrderService = Depends(get_tracked_order_service),
) -> TrackedOrderResponse:
    """Fetch a single tracked order by UUID."""
    return await service.get_order(tracked_id)


@router.patch("/{tracked_id}", response_model=TrackedOrderResponse)
async def update_tracked_order(
    tracked_id: uuid.UUID,
    payload: TrackedOrderUpdate,
    session: AsyncSession = Depends(get_db_session),
    service: TrackedOrderService = Depends(get_tracked_order_service),
) -> TrackedOrderResponse:
    """Update price, status, order ID, or mute window for a tracked order."""
    updated = await service.update_order(tracked_id, payload)
    await session.commit()
    await service.notify_changed("updated")
    return updated


@router.delete("/{tracked_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_tracked_order(
    tracked_id: uuid.UUID,
    session: AsyncSession = Depends(get_db_session),
    service: TrackedOrderService = Depends(get_tracked_order_service),
) -> Response:
    """Delete a tracked order and notify ``order-watcher``."""
    await service.delete_order(tracked_id)
    await session.commit()
    await service.notify_changed("deleted")
    return Response(status_code=status.HTTP_204_NO_CONTENT)
