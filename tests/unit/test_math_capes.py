from app.core.math_engine.capes import (
    ALL_CAPE_FACTIONS,
    CAPE_FACTIONS_BY_KEY,
    aggregate_craft_run_shopping,
    evaluate_base_cape_chain,
    evaluate_faction_cape_chain,
    evaluate_run_item_drift,
    required_cape_component_ids,
)
from app.core.math_engine.types import BmBucketEvaluation, ComponentPriceQuote


def _q(item_id: str, price: int, *, location: str = "Lymhurst") -> ComponentPriceQuote:
    return ComponentPriceQuote(
        item_id=item_id,
        unit_price=price,
        effective_buy_price=price,
        source="postgres",
        strategy="best",
        location_id="1002",
        location_name=location,
        is_missing=False,
    )


def test_all_14_cape_factions_and_verified_token_counts() -> None:
    assert len(ALL_CAPE_FACTIONS) == 14

    avalon = CAPE_FACTIONS_BY_KEY["avalon"]
    assert avalon.heart_item_id == "QUESTITEM_TOKEN_AVALON"
    assert [avalon.heart_count(t) for t in (4, 5, 6, 7, 8)] == [15, 15, 45, 75, 150]

    brec = CAPE_FACTIONS_BY_KEY["brecilien"]
    assert brec.item_suffix == "CAPEITEM_FW_BRECILIEN"
    assert brec.heart_item_id == "QUESTITEM_TOKEN_MISTS"
    assert [brec.heart_count(t) for t in (4, 5, 6, 7, 8)] == [1, 1, 3, 5, 10]

    assert CAPE_FACTIONS_BY_KEY["heretic"].heart_item_id == "T1_FACTION_FOREST_TOKEN_1"
    assert CAPE_FACTIONS_BY_KEY["morgana"].heart_item_id == "T1_FACTION_SWAMP_TOKEN_1"
    assert CAPE_FACTIONS_BY_KEY["smuggler"].heart_item_id == "T1_FACTION_CAERLEON_TOKEN_1"

    needed_t5_t6 = required_cape_component_ids([5, 6])
    assert "T5_CAPE" in needed_t5_t6
    assert "T6_CAPE@3" in needed_t5_t6
    assert "T5_RUNE" in needed_t5_t6
    assert "T6_RELIC" in needed_t5_t6
    assert "T5_CAPEITEM_SMUGGLER_BP" in needed_t5_t6
    assert "QUESTITEM_TOKEN_AVALON" in needed_t5_t6
    assert "QUESTITEM_TOKEN_MISTS" in needed_t5_t6


def test_base_cape_chain_picks_cheaper_of_buy_vs_enchant_and_falls_back() -> None:
    prices = {
        "T5_CAPE": _q("T5_CAPE", 10_000),
        "T5_CAPE@1": _q("T5_CAPE@1", 25_000),  # expensive vs enchant (10_000 + 96*100 = 19_600)
        "T5_CAPE@2": _q("T5_CAPE@2", 22_000),  # cheaper than enchant (19_600 + 96*200 = 38_800)
        # T5_CAPE@3 missing -> must fall back to enchanting T5_CAPE@2 + 96*T5_RELIC
        "T5_RUNE": _q("T5_RUNE", 100),
        "T5_SOUL": _q("T5_SOUL", 200),
        "T5_RELIC": _q("T5_RELIC", 300),
    }
    chain = evaluate_base_cape_chain(5, prices)

    assert chain[0].method == "buy_base"
    assert chain[0].unit_cost == 10_000

    assert chain[1].method == "enchant_base"
    assert chain[1].unit_cost == 19_600

    assert chain[2].method == "buy_base"
    assert chain[2].unit_cost == 22_000

    assert chain[3].method == "enchant_base"
    assert chain[3].unit_cost == 22_000 + 96 * 300
    assert {c.item_id: c.count for c in chain[3].components} == {"T5_CAPE@2": 1, "T5_RELIC": 96}


def test_faction_cape_chain_path_a_vs_path_b_and_missing_fallback() -> None:
    thetford = CAPE_FACTIONS_BY_KEY["thetford"]
    prices = {
        "T6_CAPE": _q("T6_CAPE", 20_000),
        "T6_CAPE@1": _q("T6_CAPE@1", 25_000),  # cheap .1 base -> Path A cheaper
        # T6_CAPE@2 missing, T6_SOUL cheap -> Path B wins cleanly
        "T6_RUNE": _q("T6_RUNE", 200),  # 96*200 = 19_200
        "T6_SOUL": _q("T6_SOUL", 300),  # 96*300 = 28_800
        "T6_CAPEITEM_FW_THETFORD_BP": _q("T6_CAPEITEM_FW_THETFORD_BP", 30_000),
        "T1_FACTION_SWAMP_TOKEN_1": _q("T1_FACTION_SWAMP_TOKEN_1", 40_000),  # 3 hearts at T6 = 120_000
    }
    chain = evaluate_faction_cape_chain(thetford, 6, prices)

    # .0: 20_000 + 30_000 + 3*40_000 = 170_000
    assert chain[0].unit_cost == 170_000
    assert chain[0].method == "craft_from_base"

    # .1: Path A = 25_000 + 30_000 + 120_000 = 175_000 vs Path B = 170_000 + 19_200 = 189_200
    assert chain[1].method == "craft_from_base"
    assert chain[1].unit_cost == 175_000
    assert chain[1].path_a_cost == 175_000
    assert chain[1].path_b_cost == 189_200

    # .2: T6_CAPE@2 is missing -> Path A is None, Path B enchants .1 + 96*SOUL = 175_000 + 28_800 = 203_800
    assert chain[2].method == "enchant_faction"
    assert chain[2].path_a_cost is None
    assert chain[2].path_b_cost == 203_800
    assert chain[2].unit_cost == 203_800
    assert {c.item_id: c.count for c in chain[2].components} == {
        "T6_CAPE@1": 1,
        "T6_CAPEITEM_FW_THETFORD_BP": 1,
        "T1_FACTION_SWAMP_TOKEN_1": 3,
        "T6_SOUL": 96,
    }

    # .3: T6_CAPE@3 and T6_RELIC both missing -> missing cleanly
    assert chain[3].method == "missing"
    assert chain[3].unit_cost is None
    assert "T6_RELIC" in chain[3].missing_items


def test_faction_cape_path_b_wins_when_direct_base_expensive_and_supports_station_fee() -> None:
    thetford = CAPE_FACTIONS_BY_KEY["thetford"]
    prices = {
        "T6_CAPE": _q("T6_CAPE", 20_000),
        "T6_CAPE@1": _q("T6_CAPE@1", 80_000),  # expensive direct .1 base -> Path B must win!
        "T6_RUNE": _q("T6_RUNE", 100),  # 96*100 = 9_600
        "T6_CAPEITEM_FW_THETFORD_BP": _q("T6_CAPEITEM_FW_THETFORD_BP", 30_000),
        "T1_FACTION_SWAMP_TOKEN_1": _q("T1_FACTION_SWAMP_TOKEN_1", 40_000),
    }
    item_values = {
        "T6_CAPEITEM_FW_THETFORD": 1000,  # fee @ 400/100 = 1000 * 0.1125 * 4 = 450
        "T6_CAPEITEM_FW_THETFORD@1": 2000,  # fee @ 400/100 = 2000 * 0.1125 * 4 = 900
    }
    chain = evaluate_faction_cape_chain(
        thetford,
        6,
        prices,
        station_fee_per_100=400,
        item_values_by_id=item_values,
    )

    assert chain[0].station_fee == 450
    assert chain[0].unit_cost == 170_450

    # Path A = 80_000 + 30_000 + 120_000 + 900 = 230_900
    # Path B = 170_450 + 9_600 = 180_050 (keeps .0 station fee 450, no second Toolmaker fee)
    assert chain[1].method == "enchant_faction"
    assert chain[1].path_a_cost == 230_900
    assert chain[1].path_b_cost == 180_050
    assert chain[1].unit_cost == 180_050
    assert chain[1].station_fee == 450


def test_aggregate_craft_run_shopping_and_drift_detection() -> None:
    prices = {
        "T5_CAPE": _q("T5_CAPE", 10_000),
        "T1_FACTION_SWAMP_TOKEN_1": _q("T1_FACTION_SWAMP_TOKEN_1", 40_000),
    }
    shopping = aggregate_craft_run_shopping(
        [
            (3, {"T5_CAPE": 1, "T1_FACTION_SWAMP_TOKEN_1": 1, "T5_CAPEITEM_FW_THETFORD_BP": 1}),
            (2, {"T5_CAPE": 1, "T1_FACTION_SWAMP_TOKEN_1": 1}),
        ],
        prices,
    )
    by_id = {entry.item_id: entry for entry in shopping}
    assert by_id["T5_CAPE"].quantity == 5
    assert by_id["T5_CAPE"].total_cost == 50_000
    assert by_id["T1_FACTION_SWAMP_TOKEN_1"].quantity == 5
    assert by_id["T5_CAPEITEM_FW_THETFORD_BP"].source == "needs_input"
    assert by_id["T5_CAPEITEM_FW_THETFORD_BP"].total_cost is None

    bucket_ok = BmBucketEvaluation("q1_q2", 120_000, 6, 10, 691_200, 600_000, 91_200, 15_200, None, ())
    drift_ok = evaluate_run_item_drift(5, bucket_ok)
    assert drift_ok.is_drifted is False
    assert drift_ok.shortfall_qty == 0

    bucket_low = BmBucketEvaluation("q1_q2", 120_000, 2, 10, 230_400, 200_000, 30_400, 15_200, None, ())
    drift_low = evaluate_run_item_drift(5, bucket_low)
    assert drift_low.is_drifted is True
    assert drift_low.shortfall_qty == 3
    assert drift_low.reason == "bm_depth_dropped"

    bucket_empty = BmBucketEvaluation("q1_q2", None, 0, 0, 0, 0, 0, None, None, ())
    drift_empty = evaluate_run_item_drift(2, bucket_empty)
    assert drift_empty.is_drifted is True
    assert drift_empty.reason == "no_profitable_bm_orders"
