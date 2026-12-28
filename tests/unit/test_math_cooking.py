from datetime import UTC, datetime
from decimal import Decimal

from app.core.math_engine.cooking import (
    CHOPPED_FISH_ITEM_ID,
    SEAWEED_ITEM_ID,
    evaluate_cooking_recipe,
    evaluate_fillet_sources,
    evaluate_sauces,
)
from app.core.math_engine.types import (
    CityQuote,
    ComponentPriceQuote,
    CraftRecipeSpec,
    IngredientNeed,
    MarketTaxConfig,
)


def _q(item_id: str, price: int) -> ComponentPriceQuote:
    return ComponentPriceQuote(
        item_id=item_id,
        unit_price=price,
        effective_buy_price=price,
        source="postgres",
        strategy="average",
        location_name="Avg (3 cities)",
        is_missing=False,
    )


def test_fillet_sources_compare_chopped_vs_fish_and_delta_shift() -> None:
    prices = {
        CHOPPED_FISH_ITEM_ID: _q(CHOPPED_FISH_ITEM_ID, 260),
        "T4_FISH_FRESHWATER_ALL_COMMON": _q("T4_FISH_FRESHWATER_ALL_COMMON", 880),  # 220 / fillet
        "T7_FISH_SALTWATER_ALL_COMMON": _q("T7_FISH_SALTWATER_ALL_COMMON", 2100),  # 210 / fillet -> cheapest
    }
    analysis = evaluate_fillet_sources(prices, chopped_fish_sell_price=300, fillet_delta=0)
    assert analysis.best_market_option is not None
    assert analysis.best_market_option.item_id == "T7_FISH_SALTWATER_ALL_COMMON"
    assert analysis.chosen_fillet_price == Decimal("210.00")

    shifted_plus = evaluate_fillet_sources(prices, fillet_delta=20)
    assert shifted_plus.chosen_fillet_price == Decimal("230.00")

    shifted_minus = evaluate_fillet_sources(prices, manual_fillet_price=15, fillet_delta=-20)
    assert shifted_minus.chosen_fillet_price == Decimal("1.00")  # clamped >= 1


def test_sauces_always_zero_rrr_and_compare_craft_vs_buy() -> None:
    prices = {
        SEAWEED_ITEM_ID: _q(SEAWEED_ITEM_ID, 400),
        "T1_FISHSAUCE_LEVEL1": _q("T1_FISHSAUCE_LEVEL1", 4000),  # craft = 15*200 + 400 = 3400 -> craft wins
        "T1_FISHSAUCE_LEVEL2": _q("T1_FISHSAUCE_LEVEL2", 9500),  # craft = 45*200 + 1200 = 10200 -> buy wins
        # LEVEL3 missing buy -> craft fallback
    }
    sauces = evaluate_sauces(Decimal("200.00"), prices)
    assert len(sauces) == 3

    s1, s2, s3 = sauces
    assert s1.craft_cost == 3400
    assert s1.recommended_method == "craft"
    assert s1.effective_cost == 3400
    assert s1.savings_vs_buy == 600

    assert s2.craft_cost == 10_200
    assert s2.buy_cost == 9500
    assert s2.recommended_method == "buy"
    assert s2.effective_cost == 9500
    assert s2.savings_vs_buy == -700

    assert s3.craft_cost == 135 * 200 + 9 * 400
    assert s3.buy_cost is None
    assert s3.recommended_method == "craft"


def test_cooking_recipe_rrr_applies_to_sauce_and_food_but_not_avalon_energy() -> None:
    # Avalonian Pork Omelette 7.2 (10 crafted)
    recipe = CraftRecipeSpec(
        item_id="T7_MEAL_OMELETTE_AVALON@2",
        category="food",
        tier=7,
        enchant=2,
        amount_crafted=10,
        crafting_focus=1065,
        item_value=1080,
        ingredients=(
            IngredientNeed("T8_MILK", 36, returnable=True),
            IngredientNeed("T7_MEAT", 72, returnable=True),
            IngredientNeed("T5_EGG", 18, returnable=True),
            IngredientNeed("T1_FISHSAUCE_LEVEL2", 90, returnable=True),
            IngredientNeed("QUESTITEM_TOKEN_AVALON", 90, returnable=False),
        ),
    )
    prices = {
        "T8_MILK": _q("T8_MILK", 400),
        "T7_MEAT": _q("T7_MEAT", 500),
        "T5_EGG": _q("T5_EGG", 300),
        "T1_FISHSAUCE_LEVEL2": _q("T1_FISHSAUCE_LEVEL2", 12_000),  # overridden by cheaper crafted sauce
        "QUESTITEM_TOKEN_AVALON": _q("QUESTITEM_TOKEN_AVALON", 3000),
    }
    now = datetime(2026, 12, 28, 12, 0, tzinfo=UTC)
    sells = [
        CityQuote("0007", "Thetford", None, 110_000, now),
        CityQuote("3005", "Caerleon", None, 125_000, now),
        CityQuote("5003", "Brecilien", None, 120_000, now),
    ]
    tax = MarketTaxConfig(is_premium=True, station_fee_per_100_nutrition=400)

    ev = evaluate_cooking_recipe(
        recipe,
        prices,
        sells,
        rrr_pct=Decimal("47.9"),
        tax=tax,
        sauce_cost_overrides={"T1_FISHSAUCE_LEVEL2": 10_000},
    )

    # Returnable base+sauce raw = 36*400 + 72*500 + 18*300 + 90*10000 = 14400 + 36000 + 5400 + 900000 = 955800
    # After 47.9% RRR (pay 52.1%): 955800 * 0.521 = 497971.8
    # Non-returnable Avalon energy: 90 * 3000 = 270000
    # Total ingredients = round(767971.8) = 767972
    assert ev.ingredients_cost == 767_972
    # Station fee = 1080 * 0.1125 * 10 * 4 = 4860
    assert ev.station_fee == 4860
    assert ev.total_batch_cost == 772_832
    assert ev.best_sell_location_id == "3005"
    assert ev.best_sell_price == 125_000
    # Net sell per unit = 125_000 * 0.935 = 116_875 -> batch net = 1_168_750
    assert ev.net_unit_revenue == 116_875
    assert ev.profit_per_batch == 1_168_750 - 772_832
    assert ev.silver_per_focus == Decimal("371.75")
    assert ev.missing_items == ()
