"""Pure fish fillet, fish sauce, and cooking profitability calculations."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from typing import Literal

from app.core.math_engine.economics import (
    _ensure_utc,
    calculate_roi_pct,
    effective_recipe_cost,
    net_sell_revenue,
    round_silver,
    station_usage_fee,
)
from app.core.math_engine.types import (
    CityQuote,
    ComponentPriceQuote,
    CraftRecipeSpec,
    MarketTaxConfig,
)

CHOPPED_FISH_ITEM_ID: str = "T1_FISHCHOPS"
SEAWEED_ITEM_ID: str = "T1_SEAWEED"
SELL_OUTLIER_MEDIAN_MULTIPLIER: Decimal = Decimal("2.5")

_TWO_DECIMALS = Decimal("0.01")
_FCE_DIVISOR = Decimal("10000")
_HALF = Decimal("0.5")


def effective_focus_cost(base_focus: int, focus_cost_efficiency: int = 0) -> int:
    """Compute effective Albion focus cost using ``base_focus * 0.5 ** (fce / 10000)``."""
    if base_focus <= 0:
        return 0
    if focus_cost_efficiency <= 0:
        return base_focus
    exponent = Decimal(focus_cost_efficiency) / _FCE_DIVISOR
    factor = _HALF**exponent
    return max(1, round_silver(Decimal(base_focus) * factor))


@dataclass(frozen=True, slots=True)
class FishSpec:
    """Common fish item and its chopping yield into ``T1_FISHCHOPS``."""

    item_id: str
    tier: int
    water: Literal["freshwater", "saltwater"]
    fillets_per_fish: int


FISH_FILLET_TABLE: tuple[FishSpec, ...] = (
    FishSpec("T1_FISH_FRESHWATER_ALL_COMMON", 1, "freshwater", 1),
    FishSpec("T2_FISH_FRESHWATER_ALL_COMMON", 2, "freshwater", 2),
    FishSpec("T3_FISH_FRESHWATER_ALL_COMMON", 3, "freshwater", 3),
    FishSpec("T4_FISH_FRESHWATER_ALL_COMMON", 4, "freshwater", 4),
    FishSpec("T5_FISH_FRESHWATER_ALL_COMMON", 5, "freshwater", 6),
    FishSpec("T6_FISH_FRESHWATER_ALL_COMMON", 6, "freshwater", 8),
    FishSpec("T7_FISH_FRESHWATER_ALL_COMMON", 7, "freshwater", 10),
    FishSpec("T8_FISH_FRESHWATER_ALL_COMMON", 8, "freshwater", 14),
    FishSpec("T1_FISH_SALTWATER_ALL_COMMON", 1, "saltwater", 1),
    FishSpec("T2_FISH_SALTWATER_ALL_COMMON", 2, "saltwater", 2),
    FishSpec("T3_FISH_SALTWATER_ALL_COMMON", 3, "saltwater", 3),
    FishSpec("T4_FISH_SALTWATER_ALL_COMMON", 4, "saltwater", 4),
    FishSpec("T5_FISH_SALTWATER_ALL_COMMON", 5, "saltwater", 6),
    FishSpec("T6_FISH_SALTWATER_ALL_COMMON", 6, "saltwater", 8),
    FishSpec("T7_FISH_SALTWATER_ALL_COMMON", 7, "saltwater", 10),
    FishSpec("T8_FISH_SALTWATER_ALL_COMMON", 8, "saltwater", 14),
)


@dataclass(frozen=True, slots=True)
class SauceSpec:
    """Official Albion fish sauce recipe (always 0% RRR)."""

    level: int
    item_id: str
    fillets_required: int
    seaweed_required: int


SAUCE_SPECS: tuple[SauceSpec, ...] = (
    SauceSpec(level=1, item_id="T1_FISHSAUCE_LEVEL1", fillets_required=15, seaweed_required=1),
    SauceSpec(level=2, item_id="T1_FISHSAUCE_LEVEL2", fillets_required=45, seaweed_required=3),
    SauceSpec(level=3, item_id="T1_FISHSAUCE_LEVEL3", fillets_required=135, seaweed_required=9),
)


@dataclass(frozen=True, slots=True)
class FilletSourceOption:
    """One candidate way to procure 1 unit of ``T1_FISHCHOPS``."""

    item_id: str
    kind: Literal["chopped_buy", "chopped_sell", "fish_butcher"]
    tier: int
    fillets_per_unit: int
    raw_unit_price: int | None
    cost_per_fillet: Decimal | None
    location_name: str | None = None


@dataclass(frozen=True, slots=True)
class FilletAnalysis:
    """Comparison of direct ``Chopped Fish`` vs butchering T1-T8 fish + manual ±20 shift."""

    options: tuple[FilletSourceOption, ...]
    best_market_option: FilletSourceOption | None
    chosen_fillet_price: Decimal | None
    manual_fillet_price: int | None
    fillet_delta: int


@dataclass(frozen=True, slots=True)
class SauceEvaluation:
    """Craft (0% RRR) vs direct buy-order comparison for one fish sauce level."""

    level: int
    item_id: str
    fillets_required: int
    seaweed_required: int
    craft_cost: int | None
    buy_cost: int | None
    effective_cost: int | None
    recommended_method: Literal["craft", "buy", "missing"]
    savings_vs_buy: int | None


@dataclass(frozen=True, slots=True)
class CookingEvaluation:
    """Full profitability calculation for a single cooking recipe (``.0``..``.3``)."""

    item_id: str
    tier: int
    enchant: int
    amount_crafted: int
    crafting_focus: int
    rrr_pct: Decimal
    ingredients_cost: int | None
    station_fee: int
    total_batch_cost: int | None
    unit_cost: int | None
    best_sell_location_id: str | None
    best_sell_location_name: str | None
    best_sell_price: int | None
    net_unit_revenue: int | None
    profit_per_unit: int | None
    profit_per_batch: int | None
    roi_pct: Decimal | None
    silver_per_focus: Decimal | None
    missing_items: tuple[str, ...]
    base_crafting_focus: int = 0


def evaluate_fillet_sources(
    prices: Mapping[str, ComponentPriceQuote],
    *,
    chopped_fish_sell_price: int | None = None,
    chopped_fish_sell_location_name: str | None = None,
    manual_fillet_price: int | None = None,
    fillet_delta: int = 0,
) -> FilletAnalysis:
    """Compare direct ``T1_FISHCHOPS`` (buy/sell) against butchering T1-T8 fish by buy-order."""
    options: list[FilletSourceOption] = []

    chop_quote = prices.get(CHOPPED_FISH_ITEM_ID)
    if chop_quote is not None and not chop_quote.is_missing and chop_quote.effective_buy_price is not None:
        options.append(
            FilletSourceOption(
                item_id=CHOPPED_FISH_ITEM_ID,
                kind="chopped_buy",
                tier=1,
                fillets_per_unit=1,
                raw_unit_price=chop_quote.effective_buy_price,
                cost_per_fillet=Decimal(chop_quote.effective_buy_price).quantize(_TWO_DECIMALS, rounding=ROUND_HALF_UP),
                location_name=chop_quote.location_name,
            )
        )
    else:
        options.append(
            FilletSourceOption(
                item_id=CHOPPED_FISH_ITEM_ID,
                kind="chopped_buy",
                tier=1,
                fillets_per_unit=1,
                raw_unit_price=None,
                cost_per_fillet=None,
                location_name=None,
            )
        )

    if chopped_fish_sell_price is not None and chopped_fish_sell_price > 0:
        options.append(
            FilletSourceOption(
                item_id=CHOPPED_FISH_ITEM_ID,
                kind="chopped_sell",
                tier=1,
                fillets_per_unit=1,
                raw_unit_price=chopped_fish_sell_price,
                cost_per_fillet=Decimal(chopped_fish_sell_price).quantize(_TWO_DECIMALS, rounding=ROUND_HALF_UP),
                location_name=chopped_fish_sell_location_name or "Direct Sell",
            )
        )

    for fish in FISH_FILLET_TABLE:
        quote = prices.get(fish.item_id)
        if quote is not None and not quote.is_missing and quote.effective_buy_price is not None:
            per_fillet = (Decimal(quote.effective_buy_price) / Decimal(fish.fillets_per_fish)).quantize(
                _TWO_DECIMALS, rounding=ROUND_HALF_UP
            )
            options.append(
                FilletSourceOption(
                    item_id=fish.item_id,
                    kind="fish_butcher",
                    tier=fish.tier,
                    fillets_per_unit=fish.fillets_per_fish,
                    raw_unit_price=quote.effective_buy_price,
                    cost_per_fillet=per_fillet,
                    location_name=quote.location_name,
                )
            )
        else:
            options.append(
                FilletSourceOption(
                    item_id=fish.item_id,
                    kind="fish_butcher",
                    tier=fish.tier,
                    fillets_per_unit=fish.fillets_per_fish,
                    raw_unit_price=None,
                    cost_per_fillet=None,
                    location_name=None,
                )
            )

    priced_options = [opt for opt in options if opt.cost_per_fillet is not None]
    best_market: FilletSourceOption | None = None
    if priced_options:
        best_market = min(
            priced_options,
            key=lambda opt: (opt.cost_per_fillet or Decimal("0"), opt.tier, opt.item_id),
        )

    base_price: Decimal | None
    if manual_fillet_price is not None and manual_fillet_price > 0:
        base_price = Decimal(manual_fillet_price)
    elif best_market is not None and best_market.cost_per_fillet is not None:
        base_price = best_market.cost_per_fillet
    else:
        base_price = None

    chosen: Decimal | None = None
    if base_price is not None:
        shifted = base_price + Decimal(fillet_delta)
        chosen = max(Decimal("1.00"), shifted).quantize(_TWO_DECIMALS, rounding=ROUND_HALF_UP)

    options.sort(
        key=lambda opt: (
            opt.cost_per_fillet is None,
            opt.cost_per_fillet if opt.cost_per_fillet is not None else Decimal("0"),
            opt.tier,
            opt.item_id,
        )
    )
    return FilletAnalysis(
        options=tuple(options),
        best_market_option=best_market,
        chosen_fillet_price=chosen,
        manual_fillet_price=manual_fillet_price,
        fillet_delta=fillet_delta,
    )


def evaluate_sauces(
    fillet_price: Decimal | None,
    prices: Mapping[str, ComponentPriceQuote],
) -> tuple[SauceEvaluation, ...]:
    """Compare crafting fish sauces (always 0% RRR) against buying finished sauces via buy-order."""
    seaweed_quote = prices.get(SEAWEED_ITEM_ID)
    seaweed_price = (
        seaweed_quote.effective_buy_price
        if seaweed_quote is not None and not seaweed_quote.is_missing and seaweed_quote.effective_buy_price
        else None
    )

    results: list[SauceEvaluation] = []
    for spec in SAUCE_SPECS:
        craft_cost: int | None = None
        if fillet_price is not None and fillet_price > Decimal("0") and seaweed_price is not None:
            raw_craft = fillet_price * Decimal(spec.fillets_required) + Decimal(seaweed_price * spec.seaweed_required)
            craft_cost = round_silver(raw_craft)

        buy_quote = prices.get(spec.item_id)
        buy_cost = (
            buy_quote.effective_buy_price
            if buy_quote is not None and not buy_quote.is_missing and buy_quote.effective_buy_price
            else None
        )
        is_manual_override = (
            buy_quote is not None
            and not buy_quote.is_missing
            and buy_quote.source == "override"
            and buy_cost is not None
        )

        if is_manual_override:
            recommended: Literal["craft", "buy", "missing"] = "buy"
            effective: int | None = buy_cost
        elif craft_cost is not None and (buy_cost is None or craft_cost <= buy_cost):
            recommended = "craft"
            effective = craft_cost
        elif buy_cost is not None:
            recommended = "buy"
            effective = buy_cost
        else:
            recommended = "missing"
            effective = None

        savings = (buy_cost - craft_cost) if (buy_cost is not None and craft_cost is not None) else None
        results.append(
            SauceEvaluation(
                level=spec.level,
                item_id=spec.item_id,
                fillets_required=spec.fillets_required,
                seaweed_required=spec.seaweed_required,
                craft_cost=craft_cost,
                buy_cost=buy_cost,
                effective_cost=effective,
                recommended_method=recommended,
                savings_vs_buy=savings,
            )
        )
    return tuple(results)


def _filter_high_sell_outliers(
    valid_sells: Sequence[CityQuote],
    *,
    multiplier: Decimal = SELL_OUTLIER_MEDIAN_MULTIPLIER,
) -> list[CityQuote]:
    """Drop extreme high troll sell listings (> 2.5x median for >=3 cities, or > 2.5x min for 2 cities)."""
    if len(valid_sells) < 2:
        return list(valid_sells)
    sorted_prices = sorted(q.sell_price_min for q in valid_sells if q.sell_price_min is not None)
    if len(sorted_prices) == 2:
        cap = Decimal(sorted_prices[0]) * multiplier
        filtered = [q for q in valid_sells if q.sell_price_min is not None and Decimal(q.sell_price_min) <= cap]
        return filtered or list(valid_sells)
    n = len(sorted_prices)
    mid = n // 2
    if n % 2 == 1:
        median = Decimal(sorted_prices[mid])
    else:
        median = (Decimal(sorted_prices[mid - 1]) + Decimal(sorted_prices[mid])) / Decimal("2")
    cap = median * multiplier
    filtered = [q for q in valid_sells if q.sell_price_min is not None and Decimal(q.sell_price_min) <= cap]
    return filtered or list(valid_sells)


def evaluate_cooking_recipe(
    recipe: CraftRecipeSpec,
    prices: Mapping[str, ComponentPriceQuote],
    sell_quotes: Sequence[CityQuote],
    *,
    rrr_pct: Decimal,
    tax: MarketTaxConfig,
    focus_cost_override: int | None = None,
    focus_cost_efficiency: int = 0,
    sauce_cost_overrides: Mapping[str, int] | None = None,
) -> CookingEvaluation:
    """Evaluate profitability, ROI, and silver/focus for any cooking recipe.

    RRR applies strictly to ingredients marked ``returnable=True`` (base crops/meats AND
    ``T1_FISHSAUCE_LEVEL1..3``) and NEVER applies to non-returnable items such as
    ``QUESTITEM_TOKEN_AVALON``. In Albion Online, T1-T2 crafting has 0 station usage fee.
    """
    ing_cost, missing = effective_recipe_cost(
        recipe.ingredients,
        prices,
        rrr_pct,
        unit_cost_overrides=sauce_cost_overrides,
    )
    st_fee = (
        0
        if recipe.tier <= 2
        else station_usage_fee(recipe.item_value, recipe.amount_crafted, tax.station_fee_per_100_nutrition)
    )
    focus = (
        focus_cost_override
        if focus_cost_override is not None
        else effective_focus_cost(recipe.crafting_focus, focus_cost_efficiency)
    )

    total_batch_cost = (ing_cost + st_fee) if ing_cost is not None else None
    unit_cost = (
        round_silver(Decimal(total_batch_cost) / Decimal(recipe.amount_crafted))
        if total_batch_cost is not None and recipe.amount_crafted > 0
        else None
    )

    valid_sells = [q for q in sell_quotes if q.sell_price_min is not None and q.sell_price_min > 0]
    filtered_sells = _filter_high_sell_outliers(valid_sells)
    best_sell = (
        max(
            filtered_sells,
            key=lambda q: (
                q.sell_price_min or 0,
                _ensure_utc(q.observed_at).timestamp() if q.observed_at is not None else 0.0,
                q.location_id,
            ),
        )
        if filtered_sells
        else None
    )

    best_sell_price = best_sell.sell_price_min if best_sell is not None else None
    net_unit_rev = (
        net_sell_revenue(best_sell_price, tax.effective_sell_order_total_pct) if best_sell_price is not None else None
    )

    profit_per_batch: int | None = None
    profit_per_unit: int | None = None
    roi_pct: Decimal | None = None
    silver_per_focus: Decimal | None = None

    if total_batch_cost is not None and net_unit_rev is not None and recipe.amount_crafted > 0:
        total_net_rev = net_unit_rev * recipe.amount_crafted
        profit_per_batch = total_net_rev - total_batch_cost
        profit_per_unit = round_silver(Decimal(profit_per_batch) / Decimal(recipe.amount_crafted))
        roi_pct = calculate_roi_pct(profit_per_batch, total_batch_cost)
        if focus > 0:
            silver_per_focus = (Decimal(profit_per_batch) / Decimal(focus)).quantize(
                _TWO_DECIMALS, rounding=ROUND_HALF_UP
            )

    return CookingEvaluation(
        item_id=recipe.item_id,
        tier=recipe.tier,
        enchant=recipe.enchant,
        amount_crafted=recipe.amount_crafted,
        crafting_focus=focus,
        rrr_pct=rrr_pct,
        ingredients_cost=ing_cost,
        station_fee=st_fee,
        total_batch_cost=total_batch_cost,
        unit_cost=unit_cost,
        best_sell_location_id=best_sell.location_id if best_sell is not None else None,
        best_sell_location_name=best_sell.location_name if best_sell is not None else None,
        best_sell_price=best_sell_price,
        net_unit_revenue=net_unit_rev,
        profit_per_unit=profit_per_unit,
        profit_per_batch=profit_per_batch,
        roi_pct=roi_pct,
        silver_per_focus=silver_per_focus,
        missing_items=missing,
        base_crafting_focus=recipe.crafting_focus,
    )
