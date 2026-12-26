"""Internal local NATS event bus subject names and Pydantic v2 DTOs."""

import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

SUBJECT_ORDER_UPSERTED = "albion.order.upserted"
SUBJECT_HISTORY_UPSERTED = "albion.history.upserted"
SUBJECT_TRACKED_CHANGED = "albion.tracked.changed"
SUBJECT_TRACKED_RESOLVED = "albion.tracked.resolved"
SUBJECT_ALERT_OUTBID = "albion.alert.outbid"

MarketSource = Literal["aodp_nats", "my_client"]
AuctionType = Literal["request", "offer"]
ResolvedReason = Literal["repriced", "closed", "ignored", "deleted", "competitor_gone", "dismissed"]


class OrderUpsertedEvent(BaseModel):
    """Published whenever a market order is persisted from NATS or HTTP ``-i``."""

    model_config = ConfigDict(extra="forbid")

    order_id: int
    item_id: str
    location_id: str
    quality: int = Field(ge=1, le=5)
    auction_type: AuctionType
    unit_price: int = Field(gt=0)
    amount: int = Field(gt=0)
    source: MarketSource
    observed_at: datetime
    expires_at: datetime | None = None


class HistoryUpsertedEvent(BaseModel):
    """Published whenever a market history bucket is persisted."""

    model_config = ConfigDict(extra="forbid")

    item_id: str
    location_id: str
    quality: int = Field(ge=1, le=5)
    timescale: int = Field(default=0, ge=0)
    bucket_timestamp: datetime
    item_count: int = Field(ge=0)
    avg_price: int = Field(ge=0)


class TrackedChangedEvent(BaseModel):
    """Signal telling ``order-watcher`` to reload its in-memory tracked-orders cache."""

    model_config = ConfigDict(extra="forbid")

    reason: str = "updated"
    changed_at: datetime


class CompetingOrderSummary(BaseModel):
    """Compact snapshot of a competing order shown on Telegram outbid cards."""

    model_config = ConfigDict(extra="forbid")

    order_id: int
    unit_price: int = Field(gt=0)
    amount: int = Field(gt=0)
    quality: int = Field(ge=1, le=5)
    diff: int = Field(ge=1)
    updated_at: datetime | None = None


class OutbidAlertEvent(BaseModel):
    """Published by ``order-watcher`` when a competitor undercuts a tracked order."""

    model_config = ConfigDict(extra="forbid")

    tracked_order_id: uuid.UUID
    item_id: str
    location_id: str
    quality: int = Field(ge=1, le=5)
    auction_type: AuctionType
    character_name: str | None = None
    my_price: int = Field(gt=0)
    competitor_price: int = Field(gt=0)
    competitor_amount: int = Field(gt=0)
    competitor_order_id: int
    diff: int = Field(ge=1)
    outbid_count: int = Field(default=1, ge=1)
    total_competitors_count: int = Field(default=1, ge=1)
    total_competitors_amount: int = Field(default=1, ge=1)
    competitors: list[CompetingOrderSummary] = Field(default_factory=list)
    source: MarketSource
    detected_at: datetime


class TrackedResolvedEvent(BaseModel):
    """Published when a tracked order alert should be deleted/closed across all chats."""

    model_config = ConfigDict(extra="forbid")

    tracked_order_id: uuid.UUID
    reason: ResolvedReason
    new_price: int | None = None
    resolved_at: datetime
    alert_targets: list[tuple[int, int]] = Field(default_factory=list)
