"""Pure Black Market cape crafting math for all 14 Albion cape types."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Literal

from app.core.math_engine.economics import station_usage_fee
from app.core.math_engine.types import (
    BmBucketEvaluation,
    ComponentPriceQuote,
    IngredientNeed,
    RunDriftStatus,
    ShoppingEntry,
)

CapeCraftMethod = Literal["craft_from_base", "enchant_faction", "missing"]
BaseCapeMethod = Literal["buy_base", "enchant_base", "missing"]

CAPE_ENCHANT_ARTIFACTS: int = 96
HEART_COUNTS_BY_TIER: Mapping[int, int] = {
    4: 1,
    5: 1,
    6: 3,
    7: 5,
    8: 10,
}
ENCHANT_MATERIAL_BY_LEVEL: Mapping[int, str] = {
    1: "RUNE",
    2: "SOUL",
    3: "RELIC",
}


@dataclass(frozen=True, slots=True)
class CapeFactionSpec:
    """Canonical specification for one faction/mob/special cape verified from ``items.xml``."""

    key: str
    item_suffix: str
    display_name_en: str
    display_name_ru: str
    heart_item_id: str
    heart_multiplier: int = 1

    def heart_count(self, tier: int) -> int:
        if tier not in HEART_COUNTS_BY_TIER:
            raise ValueError(f"Unsupported cape tier: {tier}")
        return HEART_COUNTS_BY_TIER[tier] * self.heart_multiplier


ALL_CAPE_FACTIONS: tuple[CapeFactionSpec, ...] = (
    # 5 Royal Faction capes
    CapeFactionSpec(
        key="bridgewatch",
        item_suffix="CAPEITEM_FW_BRIDGEWATCH",
        display_name_en="Bridgewatch Cape",
        display_name_ru="Плащ Бриджуотча",
        heart_item_id="T1_FACTION_STEPPE_TOKEN_1",
    ),
    CapeFactionSpec(
        key="fortsterling",
        item_suffix="CAPEITEM_FW_FORTSTERLING",
        display_name_en="Fort Sterling Cape",
        display_name_ru="Плащ Форт Стерлинга",
        heart_item_id="T1_FACTION_MOUNTAIN_TOKEN_1",
    ),
    CapeFactionSpec(
        key="lymhurst",
        item_suffix="CAPEITEM_FW_LYMHURST",
        display_name_en="Lymhurst Cape",
        display_name_ru="Плащ Люмхерста",
        heart_item_id="T1_FACTION_FOREST_TOKEN_1",
    ),
    CapeFactionSpec(
        key="martlock",
        item_suffix="CAPEITEM_FW_MARTLOCK",
        display_name_en="Martlock Cape",
        display_name_ru="Плащ Мартлока",
        heart_item_id="T1_FACTION_HIGHLAND_TOKEN_1",
    ),
    CapeFactionSpec(
        key="thetford",
        item_suffix="CAPEITEM_FW_THETFORD",
        display_name_en="Thetford Cape",
        display_name_ru="Плащ Тетфорда",
        heart_item_id="T1_FACTION_SWAMP_TOKEN_1",
    ),
    # 4 Special / City capes
    CapeFactionSpec(
        key="caerleon",
        item_suffix="CAPEITEM_FW_CAERLEON",
        display_name_en="Caerleon Cape",
        display_name_ru="Плащ Карлеона",
        heart_item_id="T1_FACTION_CAERLEON_TOKEN_1",
    ),
    CapeFactionSpec(
        key="brecilien",
        item_suffix="CAPEITEM_FW_BRECILIEN",
        display_name_en="Brecilien Cape",
        display_name_ru="Плащ Бресилиона",
        heart_item_id="QUESTITEM_TOKEN_MISTS",
    ),
    CapeFactionSpec(
        key="avalon",
        item_suffix="CAPEITEM_AVALON",
        display_name_en="Avalonian Cape",
        display_name_ru="Авалонский плащ",
        heart_item_id="QUESTITEM_TOKEN_AVALON",
        heart_multiplier=15,
    ),
    CapeFactionSpec(
        key="smuggler",
        item_suffix="CAPEITEM_SMUGGLER",
        display_name_en="Smuggler Cape",
        display_name_ru="Плащ контрабандиста",
        heart_item_id="T1_FACTION_CAERLEON_TOKEN_1",
    ),
    # 5 Mob-faction capes
    CapeFactionSpec(
        key="heretic",
        item_suffix="CAPEITEM_HERETIC",
        display_name_en="Heretic Cape",
        display_name_ru="Плащ еретиков",
        heart_item_id="T1_FACTION_FOREST_TOKEN_1",
    ),
    CapeFactionSpec(
        key="undead",
        item_suffix="CAPEITEM_UNDEAD",
        display_name_en="Undead Cape",
        display_name_ru="Плащ нежити",
        heart_item_id="T1_FACTION_MOUNTAIN_TOKEN_1",
    ),
    CapeFactionSpec(
        key="keeper",
        item_suffix="CAPEITEM_KEEPER",
        display_name_en="Keeper Cape",
        display_name_ru="Плащ хранителей",
        heart_item_id="T1_FACTION_HIGHLAND_TOKEN_1",
    ),
    CapeFactionSpec(
        key="morgana",
        item_suffix="CAPEITEM_MORGANA",
        display_name_en="Morgana Cape",
        display_name_ru="Плащ Морганы",
        heart_item_id="T1_FACTION_SWAMP_TOKEN_1",
    ),
    CapeFactionSpec(
        key="demon",
        item_suffix="CAPEITEM_DEMON",
        display_name_en="Demon Cape",
        display_name_ru="Демонический плащ",
        heart_item_id="T1_FACTION_STEPPE_TOKEN_1",
    ),
)

CAPE_FACTIONS_BY_KEY: Mapping[str, CapeFactionSpec] = {spec.key: spec for spec in ALL_CAPE_FACTIONS}


def base_cape_item_id(tier: int, enchant: int) -> str:
    """Return canonical base cape ID (e.g. ``T5_CAPE`` or ``T5_CAPE@2``)."""
    if enchant == 0:
        return f"T{tier}_CAPE"
    return f"T{tier}_CAPE@{enchant}"


def faction_cape_item_id(faction: CapeFactionSpec, tier: int, enchant: int) -> str:
    """Return canonical faction cape ID (e.g. ``T5_CAPEITEM_FW_THETFORD@1``)."""
    base = f"T{tier}_{faction.item_suffix}"
    return base if enchant == 0 else f"{base}@{enchant}"


def crest_item_id(faction: CapeFactionSpec, tier: int) -> str:
    """Return canonical crest/BP ID for ``faction`` and ``tier``."""
    return f"T{tier}_{faction.item_suffix}_BP"


def cape_enchant_material_id(tier: int, enchant: int) -> str:
    """Return rune/soul/relic item ID used to enchant from ``enchant - 1`` to ``enchant``."""
    mat = ENCHANT_MATERIAL_BY_LEVEL.get(enchant)
    if mat is None:
        raise ValueError(f"Unsupported cape enchant level: {enchant}")
    return f"T{tier}_{mat}"


def required_cape_component_ids(
    tiers: Sequence[int],
    factions: Sequence[CapeFactionSpec] = ALL_CAPE_FACTIONS,
) -> set[str]:
    """Return all component item IDs required to evaluate cape costs for ``tiers`` and ``factions``."""
    needed: set[str] = set()
    for tier in tiers:
        if tier not in HEART_COUNTS_BY_TIER:
            continue
        for enchant in range(4):
            needed.add(base_cape_item_id(tier, enchant))
        for enchant in (1, 2, 3):
            needed.add(cape_enchant_material_id(tier, enchant))
        for faction in factions:
            needed.add(crest_item_id(faction, tier))
            needed.add(faction.heart_item_id)
    return needed


@dataclass(frozen=True, slots=True)
class BaseCapeEval:
    """Cheapest way to obtain a plain base cape ``T{tier}_CAPE@{enchant}``."""

    item_id: str
    tier: int
    enchant: int
    unit_cost: int | None
    method: BaseCapeMethod
    components: tuple[IngredientNeed, ...]
    missing_items: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class FactionCapeEval:
    """Optimal cost & component breakdown for one faction cape ``T{tier}_{faction}@{enchant}``."""

    item_id: str
    faction_key: str
    tier: int
    enchant: int
    unit_cost: int | None
    method: CapeCraftMethod
    path_a_cost: int | None
    path_b_cost: int | None
    components: tuple[IngredientNeed, ...]
    missing_items: tuple[str, ...]
    station_fee: int = 0


def _effective_price(prices: Mapping[str, ComponentPriceQuote], item_id: str) -> int | None:
    quote = prices.get(item_id)
    if quote is None or quote.is_missing or quote.effective_buy_price is None or quote.effective_buy_price <= 0:
        return None
    return quote.effective_buy_price


def _merge_components(
    left: Sequence[IngredientNeed],
    right: Sequence[IngredientNeed],
) -> tuple[IngredientNeed, ...]:
    totals: dict[str, int] = {}
    for item in (*left, *right):
        totals[item.item_id] = totals.get(item.item_id, 0) + item.count
    return tuple(IngredientNeed(item_id=k, count=v, returnable=False) for k, v in sorted(totals.items()))


def _dedup_missing(*groups: Sequence[str]) -> tuple[str, ...]:
    seen: list[str] = []
    for group in groups:
        for item_id in group:
            if item_id not in seen:
                seen.append(item_id)
    return tuple(seen)


def evaluate_base_cape_chain(
    tier: int,
    prices: Mapping[str, ComponentPriceQuote],
) -> dict[int, BaseCapeEval]:
    """Compute optimal procurement cost for ``T{tier}_CAPE`` across enchant levels ``0..3``.

    Base capes are always bought (never crafted from cloth/leather):
    - ``.0``: buy ``T{t}_CAPE``.
    - ``.1..3``: ``min(buy T{t}_CAPE@{e}, optimal_base[e-1] + 96 * artifact)`` with
      automatic fallback when one option lacks market prices.
    """
    if tier not in HEART_COUNTS_BY_TIER:
        raise ValueError(f"Unsupported cape tier: {tier}")

    result: dict[int, BaseCapeEval] = {}

    item_0 = base_cape_item_id(tier, 0)
    price_0 = _effective_price(prices, item_0)
    if price_0 is not None:
        result[0] = BaseCapeEval(
            item_id=item_0,
            tier=tier,
            enchant=0,
            unit_cost=price_0,
            method="buy_base",
            components=(IngredientNeed(item_id=item_0, count=1, returnable=False),),
            missing_items=(),
        )
    else:
        result[0] = BaseCapeEval(
            item_id=item_0,
            tier=tier,
            enchant=0,
            unit_cost=None,
            method="missing",
            components=(),
            missing_items=(item_0,),
        )

    for enchant in (1, 2, 3):
        item_e = base_cape_item_id(tier, enchant)
        direct_price = _effective_price(prices, item_e)

        prev = result[enchant - 1]
        mat_id = cape_enchant_material_id(tier, enchant)
        mat_price = _effective_price(prices, mat_id)

        enchant_cost: int | None = None
        enchant_missing: list[str] = []
        if prev.unit_cost is None:
            enchant_missing.extend(prev.missing_items)
        if mat_price is None:
            enchant_missing.append(mat_id)
        if prev.unit_cost is not None and mat_price is not None:
            enchant_cost = prev.unit_cost + CAPE_ENCHANT_ARTIFACTS * mat_price

        if direct_price is not None and (enchant_cost is None or direct_price <= enchant_cost):
            result[enchant] = BaseCapeEval(
                item_id=item_e,
                tier=tier,
                enchant=enchant,
                unit_cost=direct_price,
                method="buy_base",
                components=(IngredientNeed(item_id=item_e, count=1, returnable=False),),
                missing_items=(),
            )
        elif enchant_cost is not None:
            result[enchant] = BaseCapeEval(
                item_id=item_e,
                tier=tier,
                enchant=enchant,
                unit_cost=enchant_cost,
                method="enchant_base",
                components=_merge_components(
                    prev.components,
                    (IngredientNeed(item_id=mat_id, count=CAPE_ENCHANT_ARTIFACTS, returnable=False),),
                ),
                missing_items=(),
            )
        else:
            result[enchant] = BaseCapeEval(
                item_id=item_e,
                tier=tier,
                enchant=enchant,
                unit_cost=None,
                method="missing",
                components=(),
                missing_items=_dedup_missing((item_e,), enchant_missing),
            )

    return result


def evaluate_faction_cape_chain(
    faction: CapeFactionSpec,
    tier: int,
    prices: Mapping[str, ComponentPriceQuote],
    *,
    base_chain: Mapping[int, BaseCapeEval] | None = None,
    station_fee_per_100: int = 0,
    item_values_by_id: Mapping[str, int] | None = None,
) -> dict[int, FactionCapeEval]:
    """Compute optimal crafting paths for ``faction`` and ``tier`` across enchant levels ``0..3``.

    - ``.0``: Path A = direct ``T{t}_CAPE`` + ``1 * crest`` + ``N * token`` (+ optional Toolmaker fee).
    - ``.1..3``:
      - **Path A (``craft_from_base``):** direct buy of ``T{t}_CAPE@{e}`` + ``1 * crest`` + ``N * token``
        (+ optional Toolmaker fee).
      - **Path B (``enchant_faction``):** optimal ``faction[e-1]`` + ``96 * rune/soul/relic`` (no second
        Toolmaker fee when enchanting at Artifact Foundry).
      Automatically falls back when one path lacks market prices.
    """
    if tier not in HEART_COUNTS_BY_TIER:
        raise ValueError(f"Unsupported cape tier: {tier}")
    if station_fee_per_100 < 0:
        raise ValueError("station_fee_per_100 must be >= 0.")

    del base_chain  # Path A strictly uses direct T{t}_CAPE@{e}; Path B handles enchanting via DP.
    crest_id = crest_item_id(faction, tier)
    crest_price = _effective_price(prices, crest_id)
    token_id = faction.heart_item_id
    token_qty = faction.heart_count(tier)
    token_price = _effective_price(prices, token_id)

    shared_missing: list[str] = []
    if crest_price is None:
        shared_missing.append(crest_id)
    if token_price is None:
        shared_missing.append(token_id)

    shared_components = (
        IngredientNeed(item_id=crest_id, count=1, returnable=False),
        IngredientNeed(item_id=token_id, count=token_qty, returnable=False),
    )

    result: dict[int, FactionCapeEval] = {}
    for enchant in range(4):
        item_id = faction_cape_item_id(faction, tier, enchant)
        direct_base_id = base_cape_item_id(tier, enchant)
        direct_base_price = _effective_price(prices, direct_base_id)

        item_val = item_values_by_id.get(item_id, 0) if item_values_by_id is not None else 0
        path_a_station_fee = station_usage_fee(item_val, 1, station_fee_per_100) if station_fee_per_100 > 0 else 0

        path_a_cost: int | None = None
        path_a_missing = list(shared_missing)
        if direct_base_price is None:
            path_a_missing.append(direct_base_id)
        elif crest_price is not None and token_price is not None:
            path_a_cost = direct_base_price + crest_price + token_qty * token_price + path_a_station_fee

        path_b_cost: int | None = None
        path_b_missing: list[str] = []
        mat_id: str | None = None
        if enchant > 0:
            prev_faction = result[enchant - 1]
            mat_id = cape_enchant_material_id(tier, enchant)
            mat_price = _effective_price(prices, mat_id)
            if prev_faction.unit_cost is None:
                path_b_missing.extend(prev_faction.missing_items)
            if mat_price is None:
                path_b_missing.append(mat_id)
            if prev_faction.unit_cost is not None and mat_price is not None:
                path_b_cost = prev_faction.unit_cost + CAPE_ENCHANT_ARTIFACTS * mat_price

        if path_a_cost is not None and (path_b_cost is None or path_a_cost <= path_b_cost):
            result[enchant] = FactionCapeEval(
                item_id=item_id,
                faction_key=faction.key,
                tier=tier,
                enchant=enchant,
                unit_cost=path_a_cost,
                method="craft_from_base",
                path_a_cost=path_a_cost,
                path_b_cost=path_b_cost,
                components=_merge_components(
                    (IngredientNeed(item_id=direct_base_id, count=1, returnable=False),),
                    shared_components,
                ),
                missing_items=(),
                station_fee=path_a_station_fee,
            )
        elif path_b_cost is not None and enchant > 0 and mat_id is not None:
            prev_faction = result[enchant - 1]
            result[enchant] = FactionCapeEval(
                item_id=item_id,
                faction_key=faction.key,
                tier=tier,
                enchant=enchant,
                unit_cost=path_b_cost,
                method="enchant_faction",
                path_a_cost=path_a_cost,
                path_b_cost=path_b_cost,
                components=_merge_components(
                    prev_faction.components,
                    (IngredientNeed(item_id=mat_id, count=CAPE_ENCHANT_ARTIFACTS, returnable=False),),
                ),
                missing_items=(),
                station_fee=prev_faction.station_fee,
            )
        else:
            result[enchant] = FactionCapeEval(
                item_id=item_id,
                faction_key=faction.key,
                tier=tier,
                enchant=enchant,
                unit_cost=None,
                method="missing",
                path_a_cost=path_a_cost,
                path_b_cost=path_b_cost,
                components=(),
                missing_items=_dedup_missing(path_a_missing, path_b_missing),
                station_fee=0,
            )

    return result


def aggregate_craft_run_shopping(
    run_items: Sequence[tuple[int, Mapping[str, int]]],
    prices: Mapping[str, ComponentPriceQuote],
) -> tuple[ShoppingEntry, ...]:
    """Sum component requirements across all uncrafted items in a team craft run."""
    totals: dict[str, int] = {}
    for quantity, components in run_items:
        if quantity <= 0:
            continue
        for comp_id, count_per_unit in components.items():
            if count_per_unit <= 0:
                continue
            totals[comp_id] = totals.get(comp_id, 0) + quantity * count_per_unit

    entries: list[ShoppingEntry] = []
    for comp_id in sorted(totals):
        qty = totals[comp_id]
        quote = prices.get(comp_id)
        if quote is None or quote.is_missing or quote.effective_buy_price is None:
            entries.append(
                ShoppingEntry(
                    item_id=comp_id,
                    quantity=qty,
                    unit_price=quote.unit_price if quote is not None else None,
                    effective_unit_price=None,
                    total_cost=None,
                    source="needs_input",
                    location_id=None,
                    location_name=None,
                )
            )
        else:
            entries.append(
                ShoppingEntry(
                    item_id=comp_id,
                    quantity=qty,
                    unit_price=quote.unit_price,
                    effective_unit_price=quote.effective_buy_price,
                    total_cost=qty * quote.effective_buy_price,
                    source=quote.source,
                    location_id=quote.location_id,
                    location_name=quote.location_name,
                )
            )
    return tuple(entries)


def evaluate_run_item_drift(
    planned_qty: int,
    bucket_eval: BmBucketEvaluation,
) -> RunDriftStatus:
    """Detect whether live Black Market profitable depth dropped below ``planned_qty``."""
    if planned_qty <= 0:
        return RunDriftStatus(
            planned_qty=planned_qty,
            current_profitable_qty=bucket_eval.profitable_qty,
            current_best_buy=bucket_eval.best_buy_price,
            is_drifted=False,
            shortfall_qty=0,
            reason=None,
        )
    if bucket_eval.profitable_qty >= planned_qty:
        return RunDriftStatus(
            planned_qty=planned_qty,
            current_profitable_qty=bucket_eval.profitable_qty,
            current_best_buy=bucket_eval.best_buy_price,
            is_drifted=False,
            shortfall_qty=0,
            reason=None,
        )
    shortfall = planned_qty - bucket_eval.profitable_qty
    reason = "no_profitable_bm_orders" if bucket_eval.profitable_qty == 0 else "bm_depth_dropped"
    return RunDriftStatus(
        planned_qty=planned_qty,
        current_profitable_qty=bucket_eval.profitable_qty,
        current_best_buy=bucket_eval.best_buy_price,
        is_drifted=True,
        shortfall_qty=shortfall,
        reason=reason,
    )
