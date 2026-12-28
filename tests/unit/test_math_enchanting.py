from decimal import Decimal

import pytest

from app.core.math_engine.enchanting import (
    detect_enchant_slot,
    enchant_material_item_id,
    evaluate_enchanting,
)
from app.core.math_engine.types import ComponentPriceQuote, MarketTaxConfig


def _q(item_id: str, price: int) -> ComponentPriceQuote:
    return ComponentPriceQuote(
        item_id=item_id,
        unit_price=price,
        effective_buy_price=price,
        source="postgres",
        strategy="average",
        is_missing=False,
    )


def test_detect_enchant_slot_for_all_four_groups() -> None:
    assert detect_enchant_slot("T6_CAPEITEM_FW_THETFORD@2") == 96
    assert detect_enchant_slot("T6_HEAD_PLATE_SET1") == 96
    assert detect_enchant_slot("T6_SHOES_LEATHER_SET2") == 96
    assert detect_enchant_slot("T6_OFF_SHIELD") == 96
    assert detect_enchant_slot("T6_ARMOR_PLATE_HELL@3") == 192
    assert detect_enchant_slot("T6_BAG@1") == 192
    assert detect_enchant_slot("T6_MAIN_SWORD") == 288
    assert detect_enchant_slot("T6_2H_BOW@2") == 384
    assert detect_enchant_slot("T6_CAPEITEM_FW_THETFORD_BP") is None
    assert detect_enchant_slot("T6_ARTEFACT_2H_BOW") is None
    assert detect_enchant_slot("T6_2H_TOOL_PICK") is None
    assert detect_enchant_slot("T6_ARMOR_GATHERER_FIBER") is None
    assert detect_enchant_slot("T6_HEAD_GATHERER_ORE") is None
    assert detect_enchant_slot("T6_MEAL_OMELETTE") is None
    assert detect_enchant_slot("T6_FURNITUREITEM_TROPHY_HEAD_BEAR") is None
    assert detect_enchant_slot("T6_MOUNT_ARMORED_HORSE") is None
    assert detect_enchant_slot("T6_VANITY_CAPE_TEST") is None
    assert detect_enchant_slot("T6_SKIN_ARMOR_KNIGHT") is None
    assert detect_enchant_slot("T6_JOURNAL_ARMOR_EMPTY") is None
    assert detect_enchant_slot("T6_TOKEN_HEAD_ARENA") is None
    assert detect_enchant_slot("T3_ARMOR_PLATE_SET1") is None


def test_evaluate_enchanting_192_armor_and_validation() -> None:
    materials = {
        "T6_RUNE": _q("T6_RUNE", 100),
        "T6_SOUL": _q("T6_SOUL", 250),
        "T6_RELIC": _q("T6_RELIC", 1000),
    }
    tax = MarketTaxConfig(is_premium=True)
    ev = evaluate_enchanting(
        tier=6,
        artifact_count=192,
        item_prices_by_enchant={0: 100_000, 1: 140_000, 2: 200_000, 3: 450_000},
        material_prices=materials,
        tax=tax,
    )
    assert len(ev.steps) == 6
    s01, s12, s23, s02, s13, s03 = ev.steps

    assert s01.materials_cost == 19_200
    assert s01.total_cost == 119_200
    assert s01.savings_vs_buying_target == 20_800
    # net_sell = 140_000 * 0.935 = 130_900 -> profit = 11_700
    assert s01.profit_vs_market == 11_700

    assert s12.materials_cost == 48_000
    assert s23.materials_cost == 192_000
    assert (s02.from_enchant, s02.to_enchant) == (0, 2)
    assert s02.materials_cost == 19_200 + 48_000
    assert s02.total_cost == 167_200
    assert s02.savings_vs_buying_target == 32_800
    # net_sell = 200_000 * 0.935 = 187_000 -> profit = 19_800
    assert s02.profit_vs_market == 19_800

    assert (s13.from_enchant, s13.to_enchant) == (1, 3)
    assert s13.materials_cost == 48_000 + 192_000
    assert s13.start_item_price == 140_000
    assert s13.total_cost == 140_000 + 240_000
    assert s13.savings_vs_buying_target == 450_000 - 380_000
    # net_sell = 450_000 * 0.935 = 420_750 -> profit = 40_750
    assert s13.profit_vs_market == 40_750

    assert s03.materials_cost == 19_200 + 48_000 + 192_000
    assert s03.total_cost == 359_200
    assert s03.savings_vs_buying_target == 90_800
    assert s03.roi_pct == Decimal("17.14")

    # Separate target_prices_by_enchant (BM Fast-Sell mode with 4% tax)
    ev_bm = evaluate_enchanting(
        tier=6,
        artifact_count=192,
        item_prices_by_enchant={0: 100_000, 1: 140_000, 2: 200_000, 3: 450_000},
        target_prices_by_enchant={0: 100_000, 1: 160_000, 2: 230_000, 3: 500_000},
        material_prices=materials,
        tax=tax,
        sell_tax_mode="bm_fast_sell",
    )
    bm_01 = ev_bm.steps[0]
    assert bm_01.start_item_price == 100_000
    assert bm_01.target_market_price == 160_000
    assert bm_01.net_sell_revenue == 153_600  # 160_000 * 0.96
    assert bm_01.profit_vs_market == 153_600 - 119_200
    # Savings vs buying target uses royal-city market price (140_000), not BM buy (160_000)
    assert bm_01.savings_vs_buying_target == 140_000 - 119_200

    with pytest.raises(ValueError):
        enchant_material_item_id(3, 1)
    with pytest.raises(ValueError):
        evaluate_enchanting(6, 100, item_prices_by_enchant={}, material_prices={}, tax=tax)
