import pytest

from app.core.catalog_parser import (
    BLACK_MARKET_LOCATION_ID,
    parse_item_metadata,
    parse_item_search_query,
    parse_items_json,
    parse_world_txt,
)


@pytest.mark.parametrize(
    ("unique_name", "expected"),
    [
        ("T5_RELIC", (5, 0, "RELIC")),
        ("T6_ARMOR_PLATE_HELL@3", (6, 3, "ARMOR")),
        ("T4_2H_BOW@1", (4, 1, "2H")),
        ("T8_BUTTER", (8, 0, "BUTTER")),
        ("UNIQUE_HIDEOUT", (None, 0, "UNIQUE")),
        ("T1_MEAL_SOUP@0", (1, 0, "MEAL")),
        ("T9_INVALID_TIER", (None, 0, "T9")),
        ("T5_RELIC@²", (5, 0, "RELIC@²")),
    ],
)
def test_parse_item_metadata(unique_name: str, expected: tuple[int | None, int, str | None]) -> None:
    assert parse_item_metadata(unique_name) == expected


def test_parse_items_json_handles_names_index_dedup_and_malformed() -> None:
    raw = [
        {
            "Index": "3787",
            "UniqueName": "T6_ARMOR_PLATE_HELL@3",
            "LocalizedNames": {"EN-US": "Master's Demon Armor", "RU-RU": "Демоническая броня (мастер)"},
        },
        {
            "Index": 2015,
            "UniqueName": "T5_RELIC",
            "LocalizedNames": None,
        },
        {
            "Index": "not-a-number",
            "UniqueName": "UNIQUE_HIDEOUT",
            "LocalizedNames": {"EN-US": "  ", "RU-RU": "Набор"},
        },
        # Duplicate UniqueName -> last entry wins
        {
            "Index": "2015",
            "UniqueName": "T5_RELIC",
            "LocalizedNames": {"EN-US": "Expert's Relic", "RU-RU": "Реликт (эксперт)"},
        },
        # Malformed entries must be skipped safely
        {"Index": "999", "UniqueName": ""},
        {"Index": "998"},
        "bad-entry",  # type: ignore[list-item]
        {"Index": True, "UniqueName": "T4_BAG"},
    ]

    parsed = parse_items_json(raw)
    by_name = {item.unique_name: item for item in parsed}

    assert set(by_name.keys()) == {"T6_ARMOR_PLATE_HELL@3", "T5_RELIC", "UNIQUE_HIDEOUT", "T4_BAG"}

    armor = by_name["T6_ARMOR_PLATE_HELL@3"]
    assert armor.albion_index == 3787
    assert armor.tier == 6
    assert armor.enchant == 3
    assert armor.name_en == "Master's Demon Armor"
    assert armor.name_ru == "Демоническая броня (мастер)"

    relic = by_name["T5_RELIC"]
    assert relic.albion_index == 2015
    assert relic.name_en == "Expert's Relic"
    assert relic.name_ru == "Реликт (эксперт)"

    hideout = by_name["UNIQUE_HIDEOUT"]
    assert hideout.albion_index is None
    assert hideout.name_en is None
    assert hideout.name_ru == "Набор"

    bag = by_name["T4_BAG"]
    assert bag.albion_index is None


def test_parse_world_txt_preserves_leading_zeros_and_duplicate_names() -> None:
    raw = """
    0007: Thetford Market
    1002: Lymhurst Market
    3003: Caerleon
    3005: Caerleon Market
    3013-Auction2: Caerleon Market
    CrystalRealm-CrystalLeague-NonLethal: Crystal Arena
    not-a-valid-line
    : Empty Id
    9999:
    0007: Thetford Market
    """
    locations = parse_world_txt(raw)
    by_id = {loc.location_id: loc for loc in locations}

    assert "0007" in by_id
    assert by_id["0007"].name == "Thetford Market"
    assert by_id["0007"].is_black_market is False

    assert by_id[BLACK_MARKET_LOCATION_ID].is_black_market is True
    assert by_id["3005"].name == "Caerleon Market"
    assert by_id["3013-Auction2"].name == "Caerleon Market"
    assert by_id["CrystalRealm-CrystalLeague-NonLethal"].name == "Crystal Arena"
    assert len(locations) == 6


def test_parse_item_search_query() -> None:
    p1 = parse_item_search_query("лук 6.2")
    assert p1.words == ("лук",) and p1.tier == 6 and p1.enchant == 2

    p2 = parse_item_search_query("куртка убийцы @3")
    assert p2.words == ("куртка", "убийцы") and p2.tier is None and p2.enchant == 3

    p3 = parse_item_search_query("броня T7")
    assert p3.words == ("броня",) and p3.tier == 7 and p3.enchant is None

    p4 = parse_item_search_query("T6_ARMOR_PLATE_HELL@3")
    assert p4.words == ("T6_ARMOR_PLATE_HELL@3",) and p4.tier is None and p4.enchant is None

    p5 = parse_item_search_query("t4@1 сумка")
    assert p5.words == ("сумка",) and p5.tier == 4 and p5.enchant == 1

    # Stage 7.7: bare tier 4..8 paired with words + Cyrillic Т/т; 1..3 not hijacked
    p6 = parse_item_search_query("демоническая броня 6")
    assert p6.words == ("демоническая", "броня") and p6.tier == 6 and p6.enchant is None

    p7 = parse_item_search_query("омлет т7.2")
    assert p7.words == ("омлет",) and p7.tier == 7 and p7.enchant == 2

    p8 = parse_item_search_query("соус 1")
    assert p8.words == ("соус", "1") and p8.tier is None and p8.enchant is None
