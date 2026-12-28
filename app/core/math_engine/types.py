"""Immutable value objects for ``app/core/math_engine/``."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Literal

PriceSourceKind = Literal["override", "my_buy_order", "postgres", "aodp_snapshot", "needs_input"]
PriceStrategyKind = Literal["override", "my_buy_order", "average", "best", "needs_input"]
BmQualityBucket = Literal["q1_q2", "q3_q4"]
BmFreshnessStatus = Literal["fresh", "warn", "stale", "unverified"]

_ZERO = Decimal("0")
_PREMIUM_MARKET_TAX = Decimal("4.0")
_NON_PREMIUM_MARKET_TAX = Decimal("8.0")
_DEFAULT_SETUP_FEE = Decimal("2.5")


@dataclass(frozen=True, slots=True)
class MarketTaxConfig:
    """Explicit fee and tax configuration for buy orders, sell orders, BM, and stations."""

    is_premium: bool = True
    include_buy_order_fee: bool = True
    buy_order_fee_pct: Decimal = _DEFAULT_SETUP_FEE
    sell_order_tax_pct: Decimal | None = None
    sell_setup_fee_pct: Decimal = _DEFAULT_SETUP_FEE
    bm_fast_sell_tax_pct: Decimal | None = None
    station_fee_per_100_nutrition: int = 400

    def __post_init__(self) -> None:
        if self.buy_order_fee_pct < _ZERO or self.buy_order_fee_pct >= Decimal("100"):
            raise ValueError("buy_order_fee_pct must be in [0, 100).")
        if self.sell_setup_fee_pct < _ZERO or self.sell_setup_fee_pct >= Decimal("100"):
            raise ValueError("sell_setup_fee_pct must be in [0, 100).")
        if self.sell_order_tax_pct is not None and (
            self.sell_order_tax_pct < _ZERO or self.sell_order_tax_pct >= Decimal("100")
        ):
            raise ValueError("sell_order_tax_pct must be in [0, 100).")
        if self.bm_fast_sell_tax_pct is not None and (
            self.bm_fast_sell_tax_pct < _ZERO or self.bm_fast_sell_tax_pct >= Decimal("100")
        ):
            raise ValueError("bm_fast_sell_tax_pct must be in [0, 100).")
        if self.station_fee_per_100_nutrition < 0:
            raise ValueError("station_fee_per_100_nutrition must be >= 0.")

    @property
    def effective_buy_fee_pct(self) -> Decimal:
        """Buy-order setup fee percentage applied when procuring components."""
        return self.buy_order_fee_pct if self.include_buy_order_fee else _ZERO

    @property
    def effective_bm_fast_sell_tax_pct(self) -> Decimal:
        """Tax percentage applied to instant fast-sell on the Black Market (4% / 8% default)."""
        if self.bm_fast_sell_tax_pct is not None:
            return self.bm_fast_sell_tax_pct
        return _PREMIUM_MARKET_TAX if self.is_premium else _NON_PREMIUM_MARKET_TAX

    @property
    def effective_sell_order_total_pct(self) -> Decimal:
        """Combined tax + setup fee for listing a regular market sell order (6.5% / 10.5% default)."""
        market_tax = (
            self.sell_order_tax_pct
            if self.sell_order_tax_pct is not None
            else (_PREMIUM_MARKET_TAX if self.is_premium else _NON_PREMIUM_MARKET_TAX)
        )
        total = market_tax + self.sell_setup_fee_pct
        return min(total, Decimal("99.99"))


@dataclass(frozen=True, slots=True)
class CityQuote:
    """Top-of-book snapshot for one item in a single city."""

    location_id: str
    location_name: str
    buy_price_max: int | None
    sell_price_min: int | None
    observed_at: datetime | None = None
    source: Literal["market_orders", "aodp_snapshot", "override", "my_buy_order"] = "market_orders"


@dataclass(frozen=True, slots=True)
class ComponentPriceQuote:
    """Resolved procurement quote for a single crafting component."""

    item_id: str
    unit_price: int | None
    effective_buy_price: int | None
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


@dataclass(frozen=True, slots=True)
class BmOrderLevel:
    """Single buy-order level on the Black Market orderbook ladder."""

    unit_price: int
    amount: int
    quality: int
    net_unit_revenue: int
    unit_profit: int
    level_profit: int


@dataclass(frozen=True, slots=True)
class BmBucketEvaluation:
    """Aggregated Black Market fast-sell depth evaluation for ``q1_q2`` or ``q3_q4``."""

    bucket: BmQualityBucket
    best_buy_price: int | None
    profitable_qty: int
    total_buy_qty: int
    total_net_revenue: int
    total_cost: int
    total_profit: int
    avg_unit_profit: int | None
    roi_pct: Decimal | None
    levels: tuple[BmOrderLevel, ...]
    q_low_profitable_qty: int = 0
    q_high_profitable_qty: int = 0


@dataclass(frozen=True, slots=True)
class IngredientNeed:
    """Single ingredient line in a crafting recipe."""

    item_id: str
    count: int
    returnable: bool = True


@dataclass(frozen=True, slots=True)
class CraftRecipeSpec:
    """Normalized crafting recipe parsed from ``ao-bin-dumps/items.xml``."""

    item_id: str
    category: str
    tier: int
    enchant: int
    amount_crafted: int
    crafting_focus: int
    item_value: int
    ingredients: tuple[IngredientNeed, ...]


@dataclass(frozen=True, slots=True)
class ShoppingEntry:
    """Aggregated component purchase line for a team craft run."""

    item_id: str
    quantity: int
    unit_price: int | None
    effective_unit_price: int | None
    total_cost: int | None
    source: PriceSourceKind
    location_id: str | None = None
    location_name: str | None = None


@dataclass(frozen=True, slots=True)
class RunDriftStatus:
    """Drift warning comparing planned craft-run quantity vs live Black Market depth."""

    planned_qty: int
    current_profitable_qty: int
    current_best_buy: int | None
    is_drifted: bool
    shortfall_qty: int
    reason: str | None = None
