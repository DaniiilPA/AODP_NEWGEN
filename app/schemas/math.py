"""Strict Pydantic v2 DTOs for Stage 7 Math Engine JSON API (``/api/v1/math/*``)."""

from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

PriceSourceKind = Literal["override", "my_buy_order", "postgres", "aodp_snapshot", "needs_input"]
PriceStrategyKind = Literal["override", "my_buy_order", "average", "best", "needs_input"]
BmQualityBucket = Literal["q1_q2", "q3_q4"]
BmFreshnessStatus = Literal["fresh", "warn", "stale", "unverified"]
CapeCraftMethod = Literal["craft_from_base", "enchant_faction", "missing"]
SauceMethod = Literal["craft", "buy", "missing"]

_INT64_MAX = 9_223_372_036_854_775_807

NonEmptyItemId = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=128)]
NonEmptyDisplayName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
NonEmptyShortCode = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=32)]
StrippedLocationId = Annotated[str, StringConstraints(strip_whitespace=True, max_length=64)]


class ComponentQuoteDTO(BaseModel):
    """Resolved procurement price for one component item."""

    item_id: str
    display_name_ru: str | None = None
    display_name_en: str | None = None
    unit_price: int | None = None
    effective_buy_price: int | None = None
    source: PriceSourceKind
    strategy: PriceStrategyKind
    location_id: str | None = None
    location_name: str | None = None
    valid_city_count: int = 0
    outlier_cities_dropped: int = 0
    spread_ratio: Decimal | None = None
    observed_at: datetime | None = None
    is_missing: bool = False
    note: str | None = None


class ScanChecklistItemDTO(BaseModel):
    """Component lacking objective market prices that should be scanned or manually entered."""

    item_id: str
    display_name_ru: str | None = None
    display_name_en: str | None = None
    reason: str
    outlier_cities_dropped: int = 0


class IngredientBreakdownDTO(BaseModel):
    """Single ingredient line with resolved price for expandable UI rows."""

    item_id: str
    display_name_ru: str | None = None
    display_name_en: str | None = None
    count: int
    returnable: bool
    unit_price: int | None = None
    effective_buy_price: int | None = None
    source: PriceSourceKind
    location_name: str | None = None


class BmOrderLevelDTO(BaseModel):
    """Single buy-order level on the Black Market orderbook ladder."""

    unit_price: int
    amount: int
    quality: int
    net_unit_revenue: int
    unit_profit: int
    level_profit: int


class BmBucketDTO(BaseModel):
    """Evaluated Black Market fast-sell depth for ``q1_q2`` or ``q3_q4``."""

    bucket: BmQualityBucket
    best_buy_price: int | None = None
    profitable_qty: int = 0
    q_low_profitable_qty: int = 0
    q_high_profitable_qty: int = 0
    total_buy_qty: int = 0
    total_net_revenue: int = 0
    total_cost: int = 0
    total_profit: int = 0
    avg_unit_profit: int | None = None
    roi_pct: Decimal | None = None
    levels: list[BmOrderLevelDTO] = Field(default_factory=list)


class CapeBmRowDTO(BaseModel):
    """Complete Black Market evaluation for one faction cape tier+enchant."""

    item_id: str
    faction_key: str
    faction_name_ru: str
    faction_name_en: str
    display_name_ru: str | None = None
    display_name_en: str | None = None
    tier: int
    enchant: int
    unit_cost: int | None = None
    station_fee: int = 0
    craft_method: CapeCraftMethod
    path_a_cost: int | None = None
    path_b_cost: int | None = None
    components: list[IngredientBreakdownDTO] = Field(default_factory=list)
    missing_items: list[str] = Field(default_factory=list)
    q1_q2: BmBucketDTO
    q3_q4: BmBucketDTO
    bm_freshness: BmFreshnessStatus
    bm_age_minutes: int | None = None
    bm_daily_volume: int | None = None


class CapesBmResponse(BaseModel):
    """Response payload for ``GET /api/v1/math/capes-bm``."""

    computed_at: datetime
    tiers: list[int] = Field(default_factory=list)
    total_variants: int
    scanned_fresh_count: int
    scanned_warn_count: int
    profitable_q1_q2_count: int
    profitable_q3_q4_count: int
    rows: list[CapeBmRowDTO] = Field(default_factory=list)
    scan_checklist: list[ScanChecklistItemDTO] = Field(default_factory=list)


class FilletSourceOptionDTO(BaseModel):
    """Candidate fillet procurement source (direct Chopped Fish or T1-T8 fish)."""

    item_id: str
    display_name_ru: str | None = None
    display_name_en: str | None = None
    kind: Literal["chopped_buy", "chopped_sell", "fish_butcher"]
    tier: int
    fillets_per_unit: int
    raw_unit_price: int | None = None
    cost_per_fillet: Decimal | None = None
    location_name: str | None = None


class FilletAnalysisDTO(BaseModel):
    """Fish fillet comparison and active sensitivity shift."""

    options: list[FilletSourceOptionDTO] = Field(default_factory=list)
    best_market_item_id: str | None = None
    best_market_cost_per_fillet: Decimal | None = None
    chosen_fillet_price: Decimal | None = None
    manual_fillet_price: int | None = None
    fillet_delta: int = 0


class SauceEvaluationDTO(BaseModel):
    """Craft (0% RRR) vs direct buy-order comparison for one fish sauce level."""

    level: int
    item_id: str
    display_name_ru: str | None = None
    display_name_en: str | None = None
    fillets_required: int
    seaweed_required: int
    craft_cost: int | None = None
    buy_cost: int | None = None
    effective_cost: int | None = None
    recommended_method: SauceMethod
    savings_vs_buy: int | None = None


class CookingDishRowDTO(BaseModel):
    """Profitability row for one cooking dish recipe."""

    item_id: str
    display_name_ru: str | None = None
    display_name_en: str | None = None
    tier: int
    enchant: int
    amount_crafted: int
    crafting_focus: int
    base_crafting_focus: int = 0
    effective_focus_cost: int = 0
    rrr_pct: Decimal
    ingredients_cost: int | None = None
    station_fee: int = 0
    total_batch_cost: int | None = None
    unit_cost: int | None = None
    best_sell_location_id: str | None = None
    best_sell_location_name: str | None = None
    best_sell_price: int | None = None
    net_unit_revenue: int | None = None
    profit_per_unit: int | None = None
    profit_per_batch: int | None = None
    roi_pct: Decimal | None = None
    silver_per_focus: Decimal | None = None
    daily_volume: int | None = None
    is_pinned: bool = False
    ingredients: list[IngredientBreakdownDTO] = Field(default_factory=list)
    missing_items: list[str] = Field(default_factory=list)


class CookingResponse(BaseModel):
    """Response payload for ``GET /api/v1/math/cooking``."""

    computed_at: datetime
    rrr_pct: Decimal
    total_recipes: int = 0
    seaweed_quote: ComponentQuoteDTO | None = None
    fillet_analysis: FilletAnalysisDTO
    sauces: list[SauceEvaluationDTO] = Field(default_factory=list)
    dishes: list[CookingDishRowDTO] = Field(default_factory=list)
    scan_checklist: list[ScanChecklistItemDTO] = Field(default_factory=list)
    missing_aodp_item_ids: list[str] = Field(default_factory=list)


class EnchantStepDTO(BaseModel):
    """Cost and market comparison for one enchant step."""

    from_enchant: int
    to_enchant: int
    materials_cost: int | None = None
    start_item_price: int | None = None
    total_cost: int | None = None
    target_market_price: int | None = None
    net_sell_revenue: int | None = None
    profit_vs_market: int | None = None
    roi_pct: Decimal | None = None
    savings_vs_buying_target: int | None = None
    missing_items: list[str] = Field(default_factory=list)


class EnchantMyBuyOrderDTO(BaseModel):
    """Active team BUY order matching enchanting materials or the selected base item."""

    item_id: str
    display_name_ru: str | None = None
    display_name_en: str | None = None
    location_id: str
    location_name: str
    my_price: int
    my_amount: int | None = None
    character_name: str | None = None


class EnchantResponse(BaseModel):
    """Response payload for ``GET /api/v1/math/enchant``."""

    computed_at: datetime
    item_id: str | None = None
    display_name_ru: str | None = None
    display_name_en: str | None = None
    tier: int
    artifact_count: int
    rune_quote: ComponentQuoteDTO
    soul_quote: ComponentQuoteDTO
    relic_quote: ComponentQuoteDTO
    steps: list[EnchantStepDTO] = Field(default_factory=list)
    my_buy_orders: list[EnchantMyBuyOrderDTO] = Field(default_factory=list)


class RefreshAodpRequest(BaseModel):
    """Request payload for ``POST /api/v1/math/refresh-aodp``."""

    item_ids: list[NonEmptyItemId] = Field(..., min_length=1, max_length=250)
    include_sell_cities: bool = False
    force: bool = False


class RefreshAodpResponse(BaseModel):
    """Result of an AODP REST fallback refresh request."""

    requested_count: int
    fetched_item_count: int
    skipped_cooldown_count: int
    snapshots_upserted: int
    cooldown_seconds: int
    partial_failure: bool = False
    warning: str | None = None


class CraftRunItemCreate(BaseModel):
    """Create payload for ``POST /api/v1/math/run/items``."""

    item_id: NonEmptyItemId
    display_name: NonEmptyDisplayName
    tier: int = Field(..., ge=4, le=8)
    enchant: int = Field(default=0, ge=0, le=4)
    faction: NonEmptyShortCode
    quantity: int = Field(..., ge=1, le=100_000)
    quality_bucket: BmQualityBucket = "q1_q2"
    craft_method: NonEmptyShortCode = "craft_from_base"
    components: dict[str, int] = Field(default_factory=dict)
    expected_unit_cost: int = Field(..., ge=0, le=_INT64_MAX)
    expected_unit_sell: int = Field(..., ge=0, le=_INT64_MAX)
    expected_total_profit: int = Field(..., ge=-_INT64_MAX, le=_INT64_MAX)


class CraftRunItemUpdate(BaseModel):
    """Partial update payload for ``PATCH /api/v1/math/run/items/{id}``."""

    quantity: int | None = Field(default=None, ge=1, le=100_000)
    is_bought: bool | None = None
    is_crafted: bool | None = None


class RunDriftDTO(BaseModel):
    """Live Black Market drift warning for a single craft-run item."""

    planned_qty: int
    current_profitable_qty: int
    current_best_buy: int | None = None
    is_drifted: bool
    shortfall_qty: int
    reason: str | None = None


class CraftRunItemResponse(BaseModel):
    """Serialized craft-run item enriched with live BM drift status."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    item_id: str
    display_name: str
    tier: int
    enchant: int
    faction: str
    quantity: int
    quality_bucket: BmQualityBucket
    craft_method: str
    components: dict[str, int] = Field(default_factory=dict)
    expected_unit_cost: int
    expected_unit_sell: int
    expected_total_profit: int
    live_unit_cost: int | None = None
    live_total_profit: int | None = None
    combined_planned_qty: int | None = None
    is_bought: bool = False
    is_crafted: bool
    created_by: str | None = None
    created_at: datetime
    updated_at: datetime
    drift: RunDriftDTO | None = None


class ShoppingEntryDTO(BaseModel):
    """Aggregated component purchase entry across all uncrafted items in the craft run."""

    item_id: str
    display_name_ru: str | None = None
    display_name_en: str | None = None
    quantity: int
    unit_price: int | None = None
    effective_unit_price: int | None = None
    total_cost: int | None = None
    source: PriceSourceKind
    location_id: str | None = None
    location_name: str | None = None


class CraftRunResponse(BaseModel):
    """Live team craft run summary with drift warnings and shopping list."""

    computed_at: datetime
    items: list[CraftRunItemResponse] = Field(default_factory=list)
    shopping_list: list[ShoppingEntryDTO] = Field(default_factory=list)
    total_quantity: int
    uncrafted_quantity: int
    total_expected_cost: int
    total_expected_revenue: int
    total_expected_profit: int
    remaining_shopping_cost: int = 0
    live_total_cost: int = 0
    live_total_profit: int = 0
    drifted_count: int


class PriceOverrideUpsert(BaseModel):
    """Upsert payload for ``PUT /api/v1/math/overrides``."""

    item_id: NonEmptyItemId
    location_id: StrippedLocationId = ""
    unit_price: int = Field(..., gt=0, le=_INT64_MAX)
    note: str | None = Field(default=None, max_length=500)


class PriceOverrideResponse(BaseModel):
    """Serialized manual price override."""

    model_config = ConfigDict(from_attributes=True)

    item_id: str
    display_name_ru: str | None = None
    display_name_en: str | None = None
    location_id: str
    location_name: str | None = None
    unit_price: int
    note: str | None = None
    updated_by: str | None = None
    updated_at: datetime


class MathItemSearchHit(BaseModel):
    """Item catalog search match for math dashboard pickers."""

    unique_name: str
    name_ru: str | None = None
    name_en: str | None = None
    tier: int | None = None
    enchant: int | None = None
    enchant_slot: int | None = None
