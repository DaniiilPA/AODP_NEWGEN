"""Pydantic v2 DTOs for tracked orders CRUD and ``myorders.ingest`` sync."""

import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

AuctionType = Literal["request", "offer"]
TrackedOrigin = Literal["manual", "auto_sync"]
TrackedStatus = Literal["active", "outbid", "paused", "done"]


class TrackedOrderCreate(BaseModel):
    """Request payload for creating a manually tracked order."""

    model_config = ConfigDict(extra="forbid")

    item_id: str = Field(..., min_length=1, max_length=128)
    location_id: str = Field(..., min_length=1, max_length=64)
    quality: int = Field(default=1, ge=1, le=5)
    auction_type: AuctionType
    my_price: int = Field(..., gt=0)
    my_amount: int | None = Field(default=None, gt=0)
    my_order_id: int | None = Field(default=None, gt=0)


class TrackedOrderUpdate(BaseModel):
    """Partial update payload for a tracked order.

    Updating ``my_price`` automatically resets ``last_notified_price`` and
    returns ``status`` to ``"active"`` (unless explicitly overridden).
    """

    model_config = ConfigDict(extra="forbid")

    my_price: int | None = Field(default=None, gt=0)
    my_amount: int | None = Field(default=None, gt=0)
    my_order_id: int | None = Field(default=None, gt=0)
    status: TrackedStatus | None = None
    muted_until: datetime | None = None
    clear_mute: bool = False


class TrackedOrderResponse(BaseModel):
    """Response DTO representing a persisted tracked order."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    item_id: str
    location_id: str
    quality: int
    auction_type: AuctionType
    my_price: int
    my_amount: int | None
    my_order_id: int | None
    origin: TrackedOrigin
    status: TrackedStatus
    last_notified_price: int | None
    last_notified_at: datetime | None
    muted_until: datetime | None
    created_at: datetime
    updated_at: datetime


class MyOrdersSyncResponse(BaseModel):
    """Summary returned by ``POST /<INGEST_SECRET>/myorders.ingest``."""

    status: str = "ok"
    received: int
    synced: int
    skipped: int
    closed: int
