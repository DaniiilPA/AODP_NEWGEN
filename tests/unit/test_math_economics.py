from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from app.core.math_engine.economics import (
    apply_buy_order_fee,
    calculate_roi_pct,
    classify_bm_freshness,
    effective_recipe_cost,
    evaluate_bm_fast_sell_bucket,
    net_sell_revenue,
    resolve_objective_buy_price,
    station_usage_fee,
)
from app.core.math_engine.types import (
    CityQuote,
    ComponentPriceQuote,
    IngredientNeed,
    MarketTaxConfig,
)


def _quote(item_id: str, effective: int) -> ComponentPriceQuote:
    return ComponentPriceQuote(
        item_id=item_id,
        unit_price=effective,
        effective_buy_price=effective,
        source="postgres",
        strategy="average",
        is_missing=False,
    )


def test_tax_config_defaults_and_custom_overrides() -> None:
    prem = MarketTaxConfig(is_premium=True, include_buy_order_fee=True)
    assert prem.effective_buy_fee_pct == Decimal("2.5")
    assert prem.effective_bm_fast_sell_tax_pct == Decimal("4.0")
    assert prem.effective_sell_order_total_pct == Decimal("6.5")

    non_prem = MarketTaxConfig(is_premium=False, include_buy_order_fee=False)
    assert non_prem.effective_buy_fee_pct == Decimal("0")
    assert non_prem.effective_bm_fast_sell_tax_pct == Decimal("8.0")
    assert non_prem.effective_sell_order_total_pct == Decimal("10.5")

    custom = MarketTaxConfig(
        is_premium=True,
        buy_order_fee_pct=Decimal("3.0"),
        bm_fast_sell_tax_pct=Decimal("5.5"),
        sell_order_tax_pct=Decimal("4.5"),
        sell_setup_fee_pct=Decimal("2.0"),
    )
    assert custom.effective_buy_fee_pct == Decimal("3.0")
    assert custom.effective_bm_fast_sell_tax_pct == Decimal("5.5")
    assert custom.effective_sell_order_total_pct == Decimal("6.5")

    with pytest.raises(ValueError):
        MarketTaxConfig(buy_order_fee_pct=Decimal("-1"))
    with pytest.raises(ValueError):
        MarketTaxConfig(station_fee_per_100_nutrition=-10)


def test_buy_order_fee_and_net_sell_revenue_and_roi() -> None:
    tax = MarketTaxConfig(is_premium=True, include_buy_order_fee=True)
    assert apply_buy_order_fee(1000, tax) == 1025
    assert apply_buy_order_fee(0, tax) == 0

    no_fee = MarketTaxConfig(is_premium=True, include_buy_order_fee=False)
    assert apply_buy_order_fee(1000, no_fee) == 1000

    assert net_sell_revenue(100_000, Decimal("4.0")) == 96_000
    assert net_sell_revenue(100_000, Decimal("8.0")) == 92_000
    assert net_sell_revenue(100_000, Decimal("6.5")) == 93_500
    assert net_sell_revenue(0, Decimal("4.0")) == 0
    assert calculate_roi_pct(25_000, 100_000) == Decimal("25.00")
    assert calculate_roi_pct(1000, 0) is None


def test_station_usage_fee_matches_albion_nutrition_formula() -> None:
    # 1080 item value * 0.1125 * 10 crafted * (400 / 100) = 4860 silver
    assert station_usage_fee(1080, 10, 400) == 4860
    assert station_usage_fee(0, 10, 400) == 0
    assert station_usage_fee(1080, 10, 0) == 0


def test_resolve_objective_buy_price_filters_outliers_and_switches_average_vs_best() -> None:
    now = datetime(2026, 12, 28, 12, 0, tzinfo=UTC)
    tax = MarketTaxConfig(is_premium=True, include_buy_order_fee=True)

    # Moderate spread (1000..1200 -> 1.20 <= 1.35) + one garbage outlier (50 vs sell 1500) -> average of valid 3
    quotes = [
        CityQuote("0007", "Thetford", 1000, 1400, now, "market_orders"),
        CityQuote("1002", "Lymhurst", 1100, 1450, now, "market_orders"),
        CityQuote("2004", "Bridgewatch", 1200, 1500, now, "market_orders"),
        CityQuote("3008", "Martlock", 50, 1500, now, "market_orders"),  # < 25% of 1500 -> outlier
    ]
    resolved = resolve_objective_buy_price("T5_CAPE", quotes, tax)
    assert resolved.is_missing is False
    assert resolved.strategy == "average"
    assert resolved.source == "postgres"
    assert resolved.unit_price == 1100
    assert resolved.effective_buy_price == 1128  # 1100 * 1.025 = 1127.5 -> 1128
    assert resolved.valid_city_count == 3
    assert resolved.outlier_cities_dropped == 1

    # Wide spread (10_000 vs 16_000 -> 1.60 > 1.35) -> best (cheapest objective) with city name
    wide_quotes = [
        CityQuote("0007", "Thetford", 10_000, 18_000, now, "aodp_snapshot"),
        CityQuote("1002", "Lymhurst", 16_000, 19_000, now, "aodp_snapshot"),
    ]
    resolved_wide = resolve_objective_buy_price("T6_CAPEITEM_AVALON_BP", wide_quotes, tax)
    assert resolved_wide.strategy == "best"
    assert resolved_wide.source == "aodp_snapshot"
    assert resolved_wide.unit_price == 10_000
    assert resolved_wide.location_id == "0007"
    assert resolved_wide.location_name == "Thetford"
    assert resolved_wide.spread_ratio == Decimal("1.60")

    # All quotes are garbage outliers -> needs_input (never fake 0)
    garbage = [
        CityQuote("0007", "Thetford", 10, 10_000, now, "market_orders"),
        CityQuote("1002", "Lymhurst", 5, 9_000, now, "market_orders"),
    ]
    resolved_garbage = resolve_objective_buy_price("RARE_ITEM", garbage, tax)
    assert resolved_garbage.is_missing is True
    assert resolved_garbage.source == "needs_input"
    assert resolved_garbage.unit_price is None
    assert resolved_garbage.outlier_cities_dropped == 2

    # Empty quotes -> needs_input
    empty = resolve_objective_buy_price("EMPTY_ITEM", [], tax)
    assert empty.is_missing is True
    assert empty.source == "needs_input"

    # Troll 1-silver buy order in a city with sell_price_min=None must be filtered using cross-city ref_sell_min
    troll_quotes = [
        CityQuote("0007", "Thetford", 1, None, now, "market_orders"),
        CityQuote("1002", "Lymhurst", 10_000, 14_000, now, "market_orders"),
        CityQuote("2004", "Bridgewatch", 11_000, 14_500, now, "market_orders"),
    ]
    resolved_troll = resolve_objective_buy_price("T6_CAPE", troll_quotes, tax)
    assert resolved_troll.is_missing is False
    assert resolved_troll.strategy == "average"
    assert resolved_troll.unit_price == 10_500
    assert resolved_troll.outlier_cities_dropped == 1

    # When ALL cities lack sell_price_min, filter outliers relative to max_buy
    no_sell_quotes = [
        CityQuote("0007", "Thetford", 1, None, now, "market_orders"),
        CityQuote("1002", "Lymhurst", 10_000, None, now, "market_orders"),
    ]
    resolved_no_sell = resolve_objective_buy_price("T6_SOUL", no_sell_quotes, tax)
    assert resolved_no_sell.unit_price == 10_000
    assert resolved_no_sell.outlier_cities_dropped == 1

    # Exact raw_spread > 1.35 (e.g. 1354 / 1000 = 1.354) picks "best" instead of rounding to 1.35
    boundary_quotes = [
        CityQuote("0007", "Thetford", 1000, 2000, now, "market_orders"),
        CityQuote("1002", "Lymhurst", 1354, 2000, now, "market_orders"),
    ]
    resolved_boundary = resolve_objective_buy_price("T5_RUNE", boundary_quotes, tax)
    assert resolved_boundary.strategy == "best"
    assert resolved_boundary.unit_price == 1000

    # Single city's troll 10x overpriced sell listing must NOT disqualify its fair buy order
    # when cross-city ref_sell is normal (min(local_sell, ref_sell) is used).
    troll_sell_quotes = [
        CityQuote("0007", "Thetford", 10_000, 100_000, now, "market_orders"),  # troll local sell
        CityQuote("1002", "Lymhurst", 11_000, 14_000, now, "market_orders"),
    ]
    resolved_troll_sell = resolve_objective_buy_price("T6_CAPE", troll_sell_quotes, tax)
    assert resolved_troll_sell.is_missing is False
    assert resolved_troll_sell.valid_city_count == 2
    assert resolved_troll_sell.outlier_cities_dropped == 0
    assert resolved_troll_sell.unit_price == 10_500

    # Stage 7.8: single sniped/ghost low sell (2_000) in 1 city must NOT disable outlier buy filtering
    # for garbage 1_000 buy orders in other cities when median sell is 30_000.
    sniped_sell_quotes = [
        CityQuote("4002", "Fort Sterling", 24_000, 2_000, now, "market_orders"),  # sniped ghost sell
        CityQuote("0007", "Thetford", 25_000, 30_000, now, "market_orders"),
        CityQuote("1002", "Lymhurst", 26_000, 30_000, now, "market_orders"),
        CityQuote("3008", "Martlock", 1_000, 30_000, now, "market_orders"),  # garbage buy
    ]
    resolved_sniped = resolve_objective_buy_price("T6_CAPEITEM_FW_THETFORD_BP", sniped_sell_quotes, tax)
    assert resolved_sniped.is_missing is False
    assert resolved_sniped.outlier_cities_dropped == 1
    assert resolved_sniped.strategy == "average"
    assert resolved_sniped.unit_price == 25_000

    # Even with only 2 cities where sell_ref < max_buy, max_buy cross-check drops garbage buy orders.
    inverted_two_city = [
        CityQuote("4002", "Fort Sterling", 25_000, 2_000, now, "market_orders"),
        CityQuote("3008", "Martlock", 1_000, 2_000, now, "market_orders"),
    ]
    resolved_inv = resolve_objective_buy_price("T6_RELIC", inverted_two_city, tax)
    assert resolved_inv.outlier_cities_dropped == 1
    assert resolved_inv.unit_price == 25_000

    # Single inflated/typo buy spike (100k, sell=None) in 1 city must NOT drop legitimate cities (16k..17k).
    spike_four_city = [
        CityQuote("0007", "Thetford", 16_000, 20_000, now, "market_orders"),
        CityQuote("1002", "Lymhurst", 16_500, 20_500, now, "market_orders"),
        CityQuote("2004", "Bridgewatch", 17_000, 21_000, now, "market_orders"),
        CityQuote("3008", "Martlock", 100_000, None, now, "market_orders"),
    ]
    resolved_spike4 = resolve_objective_buy_price("T6_CAPE", spike_four_city, tax)
    assert resolved_spike4.outlier_cities_dropped == 0
    assert resolved_spike4.strategy == "best"
    assert resolved_spike4.unit_price == 16_000

    # Same protection for a 2-city rare-item market with 1 normal city + 1 inflated spike (no inverted book).
    spike_two_city = [
        CityQuote("0007", "Thetford", 16_000, 20_000, now, "market_orders"),
        CityQuote("3008", "Martlock", 100_000, None, now, "market_orders"),
    ]
    resolved_spike2 = resolve_objective_buy_price("T7_CAPE", spike_two_city, tax)
    assert resolved_spike2.outlier_cities_dropped == 0
    assert resolved_spike2.strategy == "best"
    assert resolved_spike2.unit_price == 16_000


def test_effective_recipe_cost_applies_rrr_only_to_returnable() -> None:
    ingredients = (
        IngredientNeed("T7_MEAT", 72, returnable=True),
        IngredientNeed("T1_FISHSAUCE_LEVEL2", 90, returnable=True),
        IngredientNeed("QUESTITEM_TOKEN_AVALON", 90, returnable=False),
    )
    prices = {
        "T7_MEAT": _quote("T7_MEAT", 500),
        "T1_FISHSAUCE_LEVEL2": _quote("T1_FISHSAUCE_LEVEL2", 2000),
        "QUESTITEM_TOKEN_AVALON": _quote("QUESTITEM_TOKEN_AVALON", 3000),
    }
    # RRR 50%: (72*500 + 90*2000) * 0.5 + 90*3000 * 1.0 = 108000 + 270000 = 378000
    cost, missing = effective_recipe_cost(ingredients, prices, Decimal("50"))
    assert missing == ()
    assert cost == 378_000

    # Missing item propagates cleanly
    partial_cost, partial_missing = effective_recipe_cost(
        ingredients,
        {"T7_MEAT": _quote("T7_MEAT", 500)},
        Decimal("48.2"),
    )
    assert partial_cost is None
    assert partial_missing == ("T1_FISHSAUCE_LEVEL2", "QUESTITEM_TOKEN_AVALON")


def test_evaluate_bm_fast_sell_bucket_separates_q1_q2_and_q3_q4() -> None:
    tax = MarketTaxConfig(is_premium=True)  # 4% BM fast-sell tax
    orders = [
        (150_000, 2, 1),  # Q1: net 144_000 -> profit +44_000 each
        (120_000, 3, 2),  # Q2: net 115_200 -> profit +15_200 each
        (100_000, 5, 1),  # Q1: net 96_000 -> unprofitable (< 100_000)
        (180_000, 4, 3),  # Q3: net 172_800 -> profit +72_800 each
        (160_000, 1, 4),  # Q4: net 153_600 -> profit +53_600 each
        (250_000, 10, 5),  # Q5: ignored by both q1_q2 and q3_q4
    ]

    q12 = evaluate_bm_fast_sell_bucket("q1_q2", orders, 100_000, tax)
    assert q12.best_buy_price == 150_000
    assert q12.total_buy_qty == 10
    assert q12.profitable_qty == 5
    assert q12.q_low_profitable_qty == 2
    assert q12.q_high_profitable_qty == 3
    assert q12.total_profit == 2 * 44_000 + 3 * 15_200
    assert len(q12.levels) == 2
    assert q12.roi_pct == Decimal("26.72")

    q34 = evaluate_bm_fast_sell_bucket("q3_q4", orders, 100_000, tax)
    assert q34.best_buy_price == 180_000
    assert q34.profitable_qty == 5
    assert q34.q_low_profitable_qty == 4
    assert q34.q_high_profitable_qty == 1
    assert q34.total_profit == 4 * 72_800 + 1 * 53_600

    # Q2-only profit exposes q_low=0, q_high=3 so trader sees reroll risk
    q2_only = evaluate_bm_fast_sell_bucket("q1_q2", [(130_000, 3, 2)], 100_000, tax)
    assert q2_only.profitable_qty == 3
    assert q2_only.q_low_profitable_qty == 0
    assert q2_only.q_high_profitable_qty == 3

    empty = evaluate_bm_fast_sell_bucket("q1_q2", [], 100_000, tax)
    assert empty.profitable_qty == 0
    assert empty.q_low_profitable_qty == 0
    assert empty.q_high_profitable_qty == 0
    assert empty.best_buy_price is None


def test_classify_bm_freshness_thresholds() -> None:
    now = datetime(2026, 12, 28, 12, 0, tzinfo=UTC)
    assert classify_bm_freshness(now - timedelta(minutes=10), now, now) == ("fresh", 10)
    assert classify_bm_freshness(now - timedelta(minutes=15), now, now) == ("fresh", 15)
    assert classify_bm_freshness(now - timedelta(minutes=16), now, now) == ("warn", 16)
    assert classify_bm_freshness(now - timedelta(minutes=45), now, now) == ("warn", 45)
    assert classify_bm_freshness(now - timedelta(minutes=46), now, now) == ("stale", 46)
    assert classify_bm_freshness(None, now - timedelta(minutes=3), now) == ("unverified", 3)
    assert classify_bm_freshness(None, None, now) == ("unverified", None)

    # Naive vs aware datetimes must never raise TypeError
    naive_ts = datetime(2026, 12, 28, 11, 50)
    assert classify_bm_freshness(naive_ts, naive_ts, now) == ("fresh", 10)


def test_outlier_buy_filter_survives_no_sell_spike_and_two_city_inverted_spike() -> None:
    now = datetime(2026, 12, 28, 12, 0, tzinfo=UTC)
    naive_now = datetime(2026, 12, 28, 12, 0)
    tax = MarketTaxConfig(is_premium=True, include_buy_order_fee=False)

    # Scenario A: 5 cities without sell orders; 4 normal 10_000 + 1 spike 50_000 -> normal cities survive
    no_sell_spike = [
        CityQuote("0007", "Thetford", 10_000, None, now, "market_orders"),
        CityQuote("1002", "Lymhurst", 10_000, None, naive_now, "market_orders"),
        CityQuote("2004", "Bridgewatch", 10_000, None, now, "market_orders"),
        CityQuote("3008", "Martlock", 10_000, None, now, "market_orders"),
        CityQuote("4002", "Fort Sterling", 50_000, None, now, "market_orders"),
    ]
    res_a = resolve_objective_buy_price("T6_CREST", no_sell_spike, tax)
    assert res_a.is_missing is False
    assert res_a.unit_price == 10_000
    assert res_a.outlier_cities_dropped == 0

    # Scenario B: 2 cities where city A is healthy (buy 1000, sell 1200) and city B is inverted spike (buy 100k, sell 100)
    two_city_inverted = [
        CityQuote("0007", "Thetford", 1_000, 1_200, now, "market_orders"),
        CityQuote("1002", "Lymhurst", 100_000, 100, now, "market_orders"),
    ]
    res_b = resolve_objective_buy_price("T6_HEART", two_city_inverted, tax)
    assert res_b.is_missing is False
    assert res_b.unit_price == 1_000
    assert res_b.location_id == "0007"
