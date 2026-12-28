"""Pure JSON API router for Stage 7 Math Engine (``/api/v1/math/*``)."""

from __future__ import annotations

import uuid
from decimal import Decimal

from fastapi import APIRouter, Depends, Query, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies import get_current_user, get_math_service, verify_csrf
from app.core.exceptions import ForbiddenError, ValidationError
from app.core.math_engine.types import MarketTaxConfig
from app.db.models.auth import User
from app.db.session import get_db_session
from app.schemas.math import (
    CapesBmResponse,
    CookingResponse,
    CraftRunItemCreate,
    CraftRunItemResponse,
    CraftRunItemUpdate,
    CraftRunResponse,
    EnchantResponse,
    MathItemSearchHit,
    PriceOverrideResponse,
    PriceOverrideUpsert,
    RefreshAodpRequest,
    RefreshAodpResponse,
)
from app.services.math_service import MathService


def _set_no_store(response: Response) -> None:
    """Prevent browsers/proxies from caching authenticated live market calculations."""
    response.headers["Cache-Control"] = "no-store"


router = APIRouter(
    prefix="/api/v1/math",
    tags=["math"],
    dependencies=[Depends(get_current_user), Depends(_set_no_store)],
)


def _build_tax_config(
    is_premium: bool = Query(default=True),
    include_buy_order_fee: bool = Query(default=True),
    buy_order_fee_pct: Decimal = Query(default=Decimal("2.5"), ge=0, lt=100),
    sell_order_tax_pct: Decimal | None = Query(default=None, ge=0, lt=100),
    sell_setup_fee_pct: Decimal = Query(default=Decimal("2.5"), ge=0, lt=100),
    bm_fast_sell_tax_pct: Decimal | None = Query(default=None, ge=0, lt=100),
    station_fee_per_100: int = Query(default=400, ge=0, le=100_000),
) -> MarketTaxConfig:
    return MarketTaxConfig(
        is_premium=is_premium,
        include_buy_order_fee=include_buy_order_fee,
        buy_order_fee_pct=buy_order_fee_pct,
        sell_order_tax_pct=sell_order_tax_pct,
        sell_setup_fee_pct=sell_setup_fee_pct,
        bm_fast_sell_tax_pct=bm_fast_sell_tax_pct,
        station_fee_per_100_nutrition=station_fee_per_100,
    )


def _parse_int_csv(raw: str | None, *, default: tuple[int, ...]) -> tuple[int, ...]:
    if raw is None or not raw.strip():
        return default
    values: list[int] = []
    for part in raw.split(","):
        cleaned = part.strip()
        if cleaned.isascii() and cleaned.isdigit():
            values.append(int(cleaned))
    return tuple(values) if values else default


def _parse_str_csv(raw: str | None) -> list[str] | None:
    if raw is None or not raw.strip():
        return None
    parts = [p.strip() for p in raw.split(",") if p.strip()]
    return parts or None


def _parse_strict_int_csv(raw: str, *, field_name: str) -> tuple[int, ...]:
    values: list[int] = []
    for part in raw.split(","):
        cleaned = part.strip()
        if not cleaned:
            continue
        if not (cleaned.isascii() and cleaned.isdigit()):
            raise ValidationError(f"Invalid integer token '{cleaned}' in {field_name}.")
        values.append(int(cleaned))
    if not values:
        raise ValidationError(f"{field_name} must contain at least one integer.")
    return tuple(values)


@router.get("/capes-bm", response_model=CapesBmResponse)
async def get_capes_bm(
    tiers: str | None = Query(default="5,6", description="Comma-separated tiers in 4..8"),
    factions: str | None = Query(default=None, description="Optional comma-separated faction keys"),
    use_my_buy_orders: bool = Query(default=False),
    only_profitable: bool = Query(default=False),
    min_profit: int = Query(default=0, ge=0),
    cape_station_fee_per_100: int = Query(default=0, ge=0, le=100_000),
    tax: MarketTaxConfig = Depends(_build_tax_config),
    service: MathService = Depends(get_math_service),
) -> CapesBmResponse:
    """Evaluate Black Market fast-sell profitability across requested faction capes."""
    return await service.calculate_capes_bm(
        tiers=_parse_int_csv(tiers, default=(5, 6)),
        factions=_parse_str_csv(factions),
        tax=tax,
        use_my_buy_orders=use_my_buy_orders,
        only_profitable=only_profitable,
        min_profit=min_profit,
        cape_station_fee_per_100=cape_station_fee_per_100,
    )


@router.get("/cooking", response_model=CookingResponse)
async def get_cooking(
    rrr_pct: Decimal = Query(default=Decimal("47.9"), ge=0, lt=100),
    query: str | None = Query(default=None, max_length=128),
    tiers: str | None = Query(default=None, description="Optional comma-separated food tiers"),
    manual_fillet_price: int | None = Query(default=None, gt=0, le=100_000_000),
    fillet_delta: int = Query(default=0, ge=-100_000, le=100_000),
    use_my_buy_orders: bool = Query(default=False),
    focus_cost_efficiency: int = Query(default=0, ge=0, le=50_000),
    use_focus: bool = Query(default=True),
    limit: int = Query(default=100, ge=1, le=250),
    tax: MarketTaxConfig = Depends(_build_tax_config),
    service: MathService = Depends(get_math_service),
) -> CookingResponse:
    """Evaluate fish fillet sources, fish sauces (0% RRR), and cooking recipes."""
    parsed_tiers = _parse_strict_int_csv(tiers, field_name="tiers") if tiers is not None and tiers.strip() else None
    return await service.calculate_cooking(
        rrr_pct=rrr_pct,
        tax=tax,
        query=query,
        tiers=parsed_tiers,
        manual_fillet_price=manual_fillet_price,
        fillet_delta=fillet_delta,
        use_my_buy_orders=use_my_buy_orders,
        focus_cost_efficiency=focus_cost_efficiency,
        use_focus=use_focus,
        limit=limit,
    )


@router.get("/enchant", response_model=EnchantResponse)
async def get_enchant(
    tier: int | None = Query(default=None, ge=4, le=8),
    artifact_count: int | None = Query(default=None, description="96 | 192 | 288 | 384"),
    item_id: str | None = Query(default=None, max_length=128),
    base_price: int | None = Query(default=None, gt=0),
    sell_tax_mode: str = Query(default="sell_order", pattern="^(sell_order|bm_fast_sell)$"),
    use_my_buy_orders: bool = Query(default=False),
    tax: MarketTaxConfig = Depends(_build_tax_config),
    service: MathService = Depends(get_math_service),
) -> EnchantResponse:
    """Evaluate enchanting costs across ``96 / 192 / 288 / 384`` slots."""
    return await service.calculate_enchant(
        tier=tier,
        artifact_count=artifact_count,
        item_id=item_id,
        base_price=base_price,
        tax=tax,
        sell_tax_mode=sell_tax_mode,
        use_my_buy_orders=use_my_buy_orders,
    )


@router.post("/refresh-aodp", response_model=RefreshAodpResponse, dependencies=[Depends(verify_csrf)])
async def refresh_aodp(
    payload: RefreshAodpRequest,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db_session),
    service: MathService = Depends(get_math_service),
) -> RefreshAodpResponse:
    """Fetch fallback prices from AODP REST API into ``aodp_price_snapshots`` with cooldown."""
    if payload.force and current_user.role != "admin":
        raise ForbiddenError("Only admin users may force-refresh AODP bypassing cooldown.")
    result = await service.refresh_missing_from_aodp(payload)
    await session.commit()
    return result


@router.get("/run", response_model=CraftRunResponse)
async def get_craft_run(
    use_my_buy_orders: bool = Query(default=False),
    cape_station_fee_per_100: int = Query(default=0, ge=0, le=100_000),
    tax: MarketTaxConfig = Depends(_build_tax_config),
    service: MathService = Depends(get_math_service),
) -> CraftRunResponse:
    """Fetch live shared team craft run with BM drift warnings and shopping list."""
    return await service.get_craft_run(
        tax=tax,
        use_my_buy_orders=use_my_buy_orders,
        cape_station_fee_per_100=cape_station_fee_per_100,
    )


@router.post(
    "/run/items",
    response_model=CraftRunItemResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(verify_csrf)],
)
async def add_craft_run_item(
    payload: CraftRunItemCreate,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db_session),
    service: MathService = Depends(get_math_service),
) -> CraftRunItemResponse:
    """Add an item to the shared live craft run."""
    created = await service.add_craft_run_item(payload, created_by=current_user.username)
    await session.commit()
    return created


@router.patch(
    "/run/items/{run_item_id}",
    response_model=CraftRunItemResponse,
    dependencies=[Depends(verify_csrf)],
)
async def update_craft_run_item(
    run_item_id: uuid.UUID,
    payload: CraftRunItemUpdate,
    session: AsyncSession = Depends(get_db_session),
    service: MathService = Depends(get_math_service),
) -> CraftRunItemResponse:
    """Update quantity or crafted toggle for a craft-run item."""
    updated = await service.update_craft_run_item(run_item_id, payload)
    await session.commit()
    return updated


@router.delete(
    "/run/items/{run_item_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(verify_csrf)],
)
async def delete_craft_run_item(
    run_item_id: uuid.UUID,
    session: AsyncSession = Depends(get_db_session),
    service: MathService = Depends(get_math_service),
) -> Response:
    """Remove one item from the shared craft run."""
    await service.delete_craft_run_item(run_item_id)
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.delete("/run", status_code=status.HTTP_204_NO_CONTENT, dependencies=[Depends(verify_csrf)])
async def clear_craft_run(
    session: AsyncSession = Depends(get_db_session),
    service: MathService = Depends(get_math_service),
) -> Response:
    """Clear all items from the current shared craft run."""
    await service.clear_craft_run()
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/overrides", response_model=list[PriceOverrideResponse])
async def list_overrides(
    service: MathService = Depends(get_math_service),
) -> list[PriceOverrideResponse]:
    """List all manual team price overrides."""
    return await service.list_overrides()


@router.put("/overrides", response_model=PriceOverrideResponse, dependencies=[Depends(verify_csrf)])
async def upsert_override(
    payload: PriceOverrideUpsert,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db_session),
    service: MathService = Depends(get_math_service),
) -> PriceOverrideResponse:
    """Create or update a manual team price override."""
    saved = await service.upsert_override(payload, updated_by=current_user.username)
    await session.commit()
    return saved


@router.delete("/overrides", status_code=status.HTTP_204_NO_CONTENT, dependencies=[Depends(verify_csrf)])
async def delete_override(
    item_id: str = Query(..., min_length=1, max_length=128),
    location_id: str = Query(default="", max_length=64),
    session: AsyncSession = Depends(get_db_session),
    service: MathService = Depends(get_math_service),
) -> Response:
    """Delete a manual team price override."""
    await service.delete_override(item_id=item_id, location_id=location_id)
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/items/search", response_model=list[MathItemSearchHit])
async def search_math_items(
    q: str = Query(..., min_length=1, max_length=128),
    limit: int = Query(default=15, ge=1, le=50),
    base_only: bool = Query(default=False),
    min_tier: int | None = Query(default=None, ge=1, le=8),
    service: MathService = Depends(get_math_service),
) -> list[MathItemSearchHit]:
    """Search catalog items by RU/EN name, ID, or tier.enchant."""
    return await service.search_items(q, limit=limit, base_only=base_only, min_tier=min_tier)
