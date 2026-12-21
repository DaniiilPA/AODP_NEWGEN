"""Pydantic v2 response DTOs for the market Read API."""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class OrderBookEntry(BaseModel):
    """Single active orderbook level."""

    model_config = ConfigDict(from_attributes=True)

    order_id: int
    item_id: str
    location_id: str
    quality: int = Field(ge=1, le=5)
    auction_type: Literal["request", "offer"]
    unit_price: int = Field(gt=0)
    amount: int = Field(gt=0)
    expires_at: datetime
    source: Literal["aodp_nats", "my_client"]
    updated_at: datetime


class OrderBookResponse(BaseModel):
    """Current non-expired sell and buy orderbook snapshot with top-of-book spread."""

    item_id: str
    location_id: str
    quality: int | None = None
    best_sell: int | None = None
    best_buy: int | None = None
    spread: int | None = None
    sell_orders: list[OrderBookEntry] = Field(default_factory=list)
    buy_orders: list[OrderBookEntry] = Field(default_factory=list)


class MarketHistoryPoint(BaseModel):
    """Single aggregated market history bucket."""

    model_config = ConfigDict(from_attributes=True)

    item_id: str
    location_id: str
    quality: int = Field(ge=1, le=5)
    timescale: int = Field(ge=0, le=32767)
    bucket_timestamp: datetime
    item_count: int = Field(ge=0)
    avg_price: int = Field(ge=0)
    source: Literal["aodp_nats", "my_client"]
    updated_at: datetime


class MarketHistoryResponse(BaseModel):
    """Market history query result."""

    item_id: str
    location_id: str
    quality: int | None = None
    timescale: int | None = None
    points: list[MarketHistoryPoint] = Field(default_factory=list)


class MarketStatsResponse(BaseModel):
    """High-level platform ingestion and catalog statistics."""

    active_orders: int = Field(ge=0)
    total_orders: int = Field(ge=0)
    history_buckets: int = Field(ge=0)
    catalog_items: int = Field(ge=0)
    catalog_locations: int = Field(ge=0)
    latest_order_updated_at: datetime | None = None
    latest_gold_price: int | None = None
    latest_gold_recorded_at: datetime | None = None
