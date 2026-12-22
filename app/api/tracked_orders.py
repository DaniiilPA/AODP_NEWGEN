"""CRUD API endpoints for team tracked orders and ignored-items blacklist."""

import uuid

from fastapi import APIRouter, Depends, Query, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies import get_tracked_order_service
from app.db.session import get_db_session
from app.schemas.tracking import (
    AuctionType,
    IgnoredItemCreate,
    IgnoredItemResponse,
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
    character_name: str | None = Query(default=None),
    service: TrackedOrderService = Depends(get_tracked_order_service),
) -> list[TrackedOrderResponse]:
    """List tracked orders with optional status, side, location, and character filters."""
    return await service.list_orders(
        status=status_filter,
        auction_type=auction_type,
        location_id=location_id,
        character_name=character_name,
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


# Keep static /ignored-items routes BEFORE /{tracked_id} so FastAPI does not parse it as UUID.
@router.get("/ignored-items", response_model=list[IgnoredItemResponse])
async def list_ignored_items(
    service: TrackedOrderService = Depends(get_tracked_order_service),
) -> list[IgnoredItemResponse]:
    """List all blacklisted items/locations."""
    return await service.list_ignored_items()


@router.post("/ignored-items", response_model=IgnoredItemResponse, status_code=status.HTTP_201_CREATED)
async def add_ignored_item(
    payload: IgnoredItemCreate,
    session: AsyncSession = Depends(get_db_session),
    service: TrackedOrderService = Depends(get_tracked_order_service),
) -> IgnoredItemResponse:
    """Add an item (or item+city) to the team ignore blacklist and silence matching orders."""
    entry, resolved_events = await service.add_ignored_item(payload)
    await session.commit()
    if resolved_events:
        await service.notify_resolved(resolved_events)
    await service.notify_changed("ignored_item_added")
    return entry


@router.delete("/ignored-items", status_code=status.HTTP_204_NO_CONTENT)
async def remove_ignored_item(
    item_id: str = Query(..., min_length=1, max_length=128),
    location_id: str = Query(default="", max_length=64),
    session: AsyncSession = Depends(get_db_session),
    service: TrackedOrderService = Depends(get_tracked_order_service),
) -> Response:
    """Remove an item (or item+city) from the team ignore blacklist and reactivate uncovered orders."""
    await service.remove_ignored_item(item_id=item_id, location_id=location_id)
    await session.commit()
    await service.notify_changed("ignored_item_removed")
    return Response(status_code=status.HTTP_204_NO_CONTENT)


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
    """Update price, status, order ID, character, or mute window for a tracked order."""
    updated, resolved_event = await service.update_order(tracked_id, payload)
    await session.commit()
    if resolved_event is not None:
        await service.notify_resolved([resolved_event])
    await service.notify_changed("updated")
    return updated


@router.delete("/{tracked_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_tracked_order(
    tracked_id: uuid.UUID,
    session: AsyncSession = Depends(get_db_session),
    service: TrackedOrderService = Depends(get_tracked_order_service),
) -> Response:
    """Delete a tracked order and notify ``order-watcher`` and ``tg-notifier``."""
    resolved_event = await service.delete_order(tracked_id)
    await session.commit()
    await service.notify_resolved([resolved_event])
    await service.notify_changed("deleted")
    return Response(status_code=status.HTTP_204_NO_CONTENT)
