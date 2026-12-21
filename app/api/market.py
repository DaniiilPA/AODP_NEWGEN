"""Read-only market API endpoints."""

from datetime import datetime

from fastapi import APIRouter, Depends, Query

from app.api.dependencies import get_market_service
from app.schemas.market import MarketHistoryResponse, MarketStatsResponse, OrderBookResponse
from app.services.market_service import MarketService

router = APIRouter(prefix="/api/v1/market", tags=["market"])


@router.get("/orderbook", response_model=OrderBookResponse)
async def get_orderbook(
    item_id: str = Query(..., min_length=1, max_length=128),
    location_id: str = Query(..., min_length=1, max_length=64),
    quality: int | None = Query(default=None, ge=1, le=5),
    limit: int = Query(default=50, ge=1, le=200),
    service: MarketService = Depends(get_market_service),
) -> OrderBookResponse:
    """Fetch active sell/buy orders and top-of-book spread for an item/location."""
    return await service.get_orderbook(
        item_id=item_id,
        location_id=location_id,
        quality=quality,
        limit=limit,
    )


@router.get("/history", response_model=MarketHistoryResponse)
async def get_history(
    item_id: str = Query(..., min_length=1, max_length=128),
    location_id: str = Query(..., min_length=1, max_length=64),
    quality: int | None = Query(default=None, ge=1, le=5),
    timescale: int | None = Query(default=None, ge=0, le=32767),
    since: datetime | None = Query(default=None),
    limit: int = Query(default=100, ge=1, le=500),
    service: MarketService = Depends(get_market_service),
) -> MarketHistoryResponse:
    """Fetch aggregated market history buckets (optionally filtered by ``timescale``)."""
    return await service.get_history(
        item_id=item_id,
        location_id=location_id,
        quality=quality,
        timescale=timescale,
        since=since,
        limit=limit,
    )


@router.get("/stats", response_model=MarketStatsResponse)
async def get_stats(
    service: MarketService = Depends(get_market_service),
) -> MarketStatsResponse:
    """Fetch aggregate order, history, catalog, and latest gold price stats."""
    return await service.get_stats()
