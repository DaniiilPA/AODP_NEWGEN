"""Pydantic v2 DTOs for incoming AODP NATS and HTTP ``-i`` payloads.

Note the verified Stage 0 differences documented in ``aodp-contracts/SKILL.md``:
- ``aodp_nats``: ``LocationId`` is ``int`` (e.g., ``2004``); prices are whole silver (``÷ 1``);
  ``markethistories.deduped`` includes ``AlbionIdString``.
- ``my_client`` (HTTP ``-i`` / ``myorders.ingest``): ``LocationId`` is ``str`` (e.g., ``"1002"``);
  prices are scaled by ``10000`` (``÷ 10000``); ``markethistories.ingest`` omits ``AlbionIdString``.
"""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class RawMarketOrderPayload(BaseModel):
    """Single market order payload from either AODP NATS or HTTP ``-i``."""

    model_config = ConfigDict(extra="ignore")

    Id: int
    ItemTypeId: str
    ItemGroupTypeId: str | None = None
    LocationId: str | int
    QualityLevel: int = Field(ge=1, le=5)
    EnchantmentLevel: int = Field(default=0, ge=0)
    UnitPriceSilver: int
    Amount: int
    AuctionType: Literal["request", "offer"]
    Expires: str


class HttpMarketOrdersUpload(BaseModel):
    """HTTP ``-i`` wrapper body for ``POST /<SECRET>/marketorders.ingest``."""

    model_config = ConfigDict(extra="ignore")

    Orders: list[RawMarketOrderPayload] = Field(default_factory=list)


class RawMarketHistoryEntry(BaseModel):
    """Single history bucket inside ``MarketHistories``."""

    model_config = ConfigDict(extra="ignore")

    ItemAmount: int
    SilverAmount: int
    Timestamp: int


class RawMarketHistoryPayload(BaseModel):
    """Market history payload from either AODP NATS or HTTP ``-i``."""

    model_config = ConfigDict(extra="ignore")

    AlbionId: int
    AlbionIdString: str | None = None
    LocationId: str | int
    QualityLevel: int = Field(default=1, ge=1, le=5)
    Timescale: int = 0
    MarketHistories: list[RawMarketHistoryEntry] = Field(default_factory=list)


class RawGoldPricePayload(BaseModel):
    """Gold price payload supporting single-point and parallel-list formats."""

    model_config = ConfigDict(extra="ignore")

    Price: int | None = None
    Timestamp: str | int | None = None
    Prices: list[int] = Field(default_factory=list)
    Timestamps: list[str | int] = Field(default_factory=list)


class MyOrdersIngestPayload(BaseModel):
    """Private ``POST /<SECRET>/myorders.ingest`` own-order snapshot payload."""

    model_config = ConfigDict(extra="ignore")

    AuctionType: Literal["request", "offer"]
    IsFullSnapshot: bool = True
    CharacterName: str | None = Field(default=None, max_length=64)
    LocationId: str | int | None = None
    Orders: list[RawMarketOrderPayload] = Field(default_factory=list)
