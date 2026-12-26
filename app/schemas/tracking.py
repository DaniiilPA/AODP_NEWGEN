"""Pydantic v2 DTOs for tracked orders CRUD, ignores, heartbeats, and ``myorders.ingest``."""

import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

AuctionType = Literal["request", "offer"]
TrackedOrigin = Literal["manual", "auto_sync"]
TrackedStatus = Literal["active", "outbid", "ignored", "paused", "done"]

_MAX_PG_INT32 = 2_147_483_647
_MAX_PG_INT64 = 9_223_372_036_854_775_807


class TrackedOrderCreate(BaseModel):
    """Request payload for creating a manually tracked order."""

    model_config = ConfigDict(extra="forbid")

    item_id: str = Field(..., min_length=1, max_length=128)
    location_id: str = Field(..., min_length=1, max_length=64)
    quality: int = Field(default=1, ge=1, le=5)
    auction_type: AuctionType
    my_price: int = Field(..., gt=0, le=_MAX_PG_INT64)
    my_amount: int | None = Field(default=None, gt=0, le=_MAX_PG_INT32)
    my_order_id: int | None = Field(default=None, gt=0, le=_MAX_PG_INT64)
    character_name: str | None = Field(default=None, max_length=64)


class TrackedOrderUpdate(BaseModel):
    """Partial update payload for a tracked order.

    Updating ``my_price`` automatically resets ``outbid_count``, ``last_notified_price``,
    clears seen competitors, and returns ``status`` to ``"active"`` (unless overridden).
    """

    model_config = ConfigDict(extra="forbid")

    my_price: int | None = Field(default=None, gt=0, le=_MAX_PG_INT64)
    my_amount: int | None = Field(default=None, gt=0, le=_MAX_PG_INT32)
    my_order_id: int | None = Field(default=None, gt=0, le=_MAX_PG_INT64)
    character_name: str | None = Field(default=None, max_length=64)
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
    character_name: str | None
    origin: TrackedOrigin
    status: TrackedStatus
    outbid_count: int
    last_notified_price: int | None
    last_notified_at: datetime | None
    alert_dismissed: bool = False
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
    snapshot_applied: bool = True


class IgnoredItemCreate(BaseModel):
    """Request payload for adding an item (or item+city) to the team blacklist."""

    model_config = ConfigDict(extra="forbid")

    item_id: str = Field(..., min_length=1, max_length=128)
    location_id: str = Field(default="", max_length=64)


class IgnoredItemResponse(BaseModel):
    """Response DTO representing a persisted blacklist entry."""

    model_config = ConfigDict(from_attributes=True)

    item_id: str
    location_id: str
    created_at: datetime


class ClientHeartbeatResponse(BaseModel):
    """Response DTO summarizing an ingest client's latest activity."""

    model_config = ConfigDict(from_attributes=True)

    client_label: str
    last_endpoint: str
    last_seen_at: datetime
    total_requests: int
