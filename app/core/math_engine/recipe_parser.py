"""Memory-bounded streaming XML parser for official ``ao-bin-dumps/items.xml`` recipes.

This module lives in ``app/core/`` and uses only Python stdlib ``xml.etree.ElementTree``.
It parses only the trusted official ``ao-data/ao-bin-dumps`` catalog dump, clearing each
top-level item element immediately after extraction to stay well under 25 MB RAM on 1 GB VPS.
"""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET  # noqa: S405 - parses trusted official ao-bin-dumps items.xml
from collections.abc import Mapping
from typing import BinaryIO

from app.core.math_engine.types import CraftRecipeSpec, IngredientNeed

_BASE_CAPE_RE = re.compile(r"^T([4-8])_CAPE$")
_FACTION_CAPE_RE = re.compile(r"^T([4-8])_CAPEITEM_.+$")
_MEAL_RE = re.compile(r"^T([1-8])_MEAL_.+$")
_SAUCE_RE = re.compile(r"^T1_FISHSAUCE_LEVEL([1-3])$")

_TOP_LEVEL_ITEM_TAGS: frozenset[str] = frozenset(
    {
        "simpleitem",
        "consumableitem",
        "consumablefrominventoryitem",
        "equipmentitem",
        "weapon",
        "mount",
        "farmableitem",
        "trackingitem",
        "journalitem",
        "killtrophy",
        "furnitureitem",
        "crystalleagueitem",
        "siegebanner",
    }
)


def _parse_int(raw: str | None, default: int = 0) -> int:
    if not raw:
        return default
    stripped = raw.strip()
    if stripped.isascii() and stripped.isdigit():
        return int(stripped)
    try:
        return int(float(stripped))
    except ValueError:
        return default


def _classify_recipe_category(tag: str, unique_name: str) -> tuple[str, int] | None:
    if tag == "consumableitem":
        m_meal = _MEAL_RE.match(unique_name)
        if m_meal:
            return "food", int(m_meal.group(1))
        return None
    if tag == "simpleitem":
        if _SAUCE_RE.match(unique_name):
            return "sauce", 1
        return None
    if tag == "equipmentitem":
        if unique_name.endswith("_BP"):
            return None
        m_base = _BASE_CAPE_RE.match(unique_name)
        if m_base:
            return "base_cape", int(m_base.group(1))
        m_faction = _FACTION_CAPE_RE.match(unique_name)
        if m_faction:
            return "cape", int(m_faction.group(1))
    return None


def _extract_ingredients(
    cr_elem: ET.Element,
    *,
    force_non_returnable: bool = False,
) -> tuple[IngredientNeed, ...]:
    ingredients: list[IngredientNeed] = []
    for res in cr_elem.findall("craftresource"):
        res_name = (res.attrib.get("uniquename") or "").strip()
        count = _parse_int(res.attrib.get("count"), default=0)
        if not res_name or count <= 0:
            continue
        res_ench = _parse_int(res.attrib.get("enchantmentlevel"), default=0)
        if res_ench > 0 and "@" not in res_name:
            res_name = f"{res_name}@{res_ench}"
        max_ret = res.attrib.get("maxreturnamount")
        returnable = False if force_non_returnable else (max_ret != "0")
        ingredients.append(IngredientNeed(item_id=res_name, count=count, returnable=returnable))
    return tuple(ingredients)


def _derive_item_value(
    explicit_iv: int | None,
    ingredients: tuple[IngredientNeed, ...],
    amount_crafted: int,
    item_values: Mapping[str, int],
) -> int:
    if explicit_iv is not None and explicit_iv > 0:
        return explicit_iv
    total_res_iv = sum(item_values.get(ing.item_id, 0) * ing.count for ing in ingredients)
    if total_res_iv <= 0 or amount_crafted <= 0:
        return 0
    return total_res_iv // amount_crafted


_DERIVABLE_ITEM_TAGS: frozenset[str] = frozenset({"simpleitem", "consumableitem", "equipmentitem"})


def _extract_light_craft_def(cr_elem: ET.Element) -> tuple[int, tuple[tuple[str, int], ...]] | None:
    amount_crafted = max(1, _parse_int(cr_elem.attrib.get("amountcrafted"), default=1))
    pairs: list[tuple[str, int]] = []
    for res in cr_elem.findall("craftresource"):
        res_name = (res.attrib.get("uniquename") or "").strip()
        count = _parse_int(res.attrib.get("count"), default=0)
        if not res_name or count <= 0:
            continue
        res_ench = _parse_int(res.attrib.get("enchantmentlevel"), default=0)
        if res_ench > 0 and "@" not in res_name:
            res_name = f"{res_name}@{res_ench}"
        pairs.append((res_name, count))
    if not pairs:
        return None
    return amount_crafted, tuple(pairs)


def _build_recipe_spec(
    *,
    item_id: str,
    category: str,
    tier: int,
    enchant: int,
    cr_elem: ET.Element,
    explicit_iv: int | None,
    item_values: Mapping[str, int],
) -> CraftRecipeSpec | None:
    ingredients = _extract_ingredients(cr_elem, force_non_returnable=(category == "sauce"))
    if not ingredients:
        return None
    amount_crafted = max(1, _parse_int(cr_elem.attrib.get("amountcrafted"), default=1))
    crafting_focus = max(0, _parse_int(cr_elem.attrib.get("craftingfocus"), default=0))
    item_value = _derive_item_value(explicit_iv, ingredients, amount_crafted, item_values)
    return CraftRecipeSpec(
        item_id=item_id,
        category=category,
        tier=tier,
        enchant=enchant,
        amount_crafted=amount_crafted,
        crafting_focus=crafting_focus,
        item_value=item_value,
        ingredients=ingredients,
    )


def parse_items_xml_recipes(stream: BinaryIO) -> list[CraftRecipeSpec]:
    """Stream-parse ``items.xml`` extracting food, sauce, and cape recipes with bounded memory.

    Uses ``events=("start", "end")`` with depth tracking and clears every direct child
    element (and detaches it from ``root``) regardless of tag so peak memory stays small
    even on the full 35+ MB ``ao-bin-dumps/items.xml`` dump.
    """
    item_values: dict[str, int] = {}
    # Lightweight (amount_crafted, ((ing_id, count), ...)) map for recursive Pass 2 derivation
    # across intermediate crafted goods (fish sauces, flour, butter, bread, base capes).
    craft_defs: dict[str, tuple[int, tuple[tuple[str, int], ...]]] = {}
    recipes_by_id: dict[str, CraftRecipeSpec] = {}
    # Defer derived item_value calculation to pass 2 so ingredients appearing after a recipe
    # and multi-step crafted intermediates (e.g. fish sauces) are resolved recursively.
    raw_explicit_iv: dict[str, int | None] = {}
    enchant_parent_iv: dict[str, int | None] = {}

    root: ET.Element | None = None
    depth = 0

    for event, elem in ET.iterparse(stream, events=("start", "end")):  # noqa: S314 - official ao-bin-dumps XML
        if event == "start":
            if root is None:
                root = elem
            depth += 1
            continue

        depth -= 1
        # Only direct children of <items> (depth == 1 after decrementing from 2 -> 1) are top-level entries.
        if depth != 1:
            continue

        tag = elem.tag
        if tag in _TOP_LEVEL_ITEM_TAGS:
            unique_name = (elem.attrib.get("uniquename") or "").strip()
            raw_iv = elem.attrib.get("itemvalue")
            explicit_iv = _parse_int(raw_iv, default=-1) if raw_iv is not None else None
            # Treat explicit itemvalue <= 0 (e.g. T1_FISHSAUCE_LEVEL1 itemvalue="0") as derivable.
            positive_iv = explicit_iv if (explicit_iv is not None and explicit_iv > 0) else None

            if unique_name and positive_iv is not None:
                item_values[unique_name] = positive_iv

            base_cr = elem.find("craftingrequirements") if unique_name else None
            if unique_name and tag in _DERIVABLE_ITEM_TAGS and positive_iv is None and base_cr is not None:
                light_def = _extract_light_craft_def(base_cr)
                if light_def is not None:
                    craft_defs[unique_name] = light_def

            classified = _classify_recipe_category(tag, unique_name) if unique_name else None
            if classified is not None:
                category, tier = classified
                if base_cr is not None:
                    spec = _build_recipe_spec(
                        item_id=unique_name,
                        category=category,
                        tier=tier,
                        enchant=0,
                        cr_elem=base_cr,
                        explicit_iv=positive_iv,
                        item_values=item_values,
                    )
                    if spec is not None:
                        recipes_by_id[spec.item_id] = spec
                        raw_explicit_iv[spec.item_id] = positive_iv
                        craft_defs[spec.item_id] = (
                            spec.amount_crafted,
                            tuple((ing.item_id, ing.count) for ing in spec.ingredients),
                        )

                for ench_elem in elem.findall("./enchantments/enchantment"):
                    ench_level = _parse_int(ench_elem.attrib.get("enchantmentlevel"), default=0)
                    if ench_level < 1 or ench_level > 4:
                        continue
                    ench_cr = ench_elem.find("craftingrequirements")
                    if ench_cr is None:
                        continue
                    # Do NOT blindly inherit .0 explicit itemvalue onto <enchantment> when omitted,
                    # so enchanted meals derive accurate station fees from fish sauces & resources.
                    ench_raw_iv = ench_elem.attrib.get("itemvalue")
                    ench_parsed_iv = _parse_int(ench_raw_iv, default=-1) if ench_raw_iv is not None else None
                    ench_positive_iv = ench_parsed_iv if (ench_parsed_iv is not None and ench_parsed_iv > 0) else None
                    ench_item_id = f"{unique_name}@{ench_level}"
                    if ench_positive_iv is not None:
                        item_values[ench_item_id] = ench_positive_iv
                    spec = _build_recipe_spec(
                        item_id=ench_item_id,
                        category=category,
                        tier=tier,
                        enchant=ench_level,
                        cr_elem=ench_cr,
                        explicit_iv=ench_positive_iv,
                        item_values=item_values,
                    )
                    if spec is not None:
                        recipes_by_id[spec.item_id] = spec
                        raw_explicit_iv[spec.item_id] = ench_positive_iv
                        enchant_parent_iv[spec.item_id] = positive_iv
                        craft_defs[spec.item_id] = (
                            spec.amount_crafted,
                            tuple((ing.item_id, ing.count) for ing in spec.ingredients),
                        )

        elem.clear()
        if root is not None:
            root.clear()

    # Pass 2: recursively resolve item_value across all crafted intermediates with memoization
    # and cycle protection, then backfill every recipe lacking a positive explicit itemvalue.
    resolved_iv: dict[str, int] = dict(item_values)

    def _resolve_iv(target_id: str, visiting: set[str]) -> int:
        if target_id in resolved_iv:
            return resolved_iv[target_id]
        if target_id in visiting:
            return 0
        cdef = craft_defs.get(target_id)
        if cdef is None:
            resolved_iv[target_id] = 0
            return 0
        amount_crafted, ing_pairs = cdef
        visiting.add(target_id)
        total_res_iv = sum(_resolve_iv(ing_id, visiting) * count for ing_id, count in ing_pairs)
        visiting.discard(target_id)
        derived = (total_res_iv // amount_crafted) if (total_res_iv > 0 and amount_crafted > 0) else 0
        resolved_iv[target_id] = derived
        return derived

    final_recipes: list[CraftRecipeSpec] = []
    for item_id in sorted(recipes_by_id):
        spec = recipes_by_id[item_id]
        explicit = raw_explicit_iv.get(item_id)
        if explicit is not None and explicit > 0:
            final_iv = explicit
        else:
            derived = _resolve_iv(item_id, set())
            if derived <= 0:
                fallback = enchant_parent_iv.get(item_id)
                final_iv = fallback if (fallback is not None and fallback > 0) else 0
            else:
                final_iv = derived
        if final_iv != spec.item_value:
            spec = CraftRecipeSpec(
                item_id=spec.item_id,
                category=spec.category,
                tier=spec.tier,
                enchant=spec.enchant,
                amount_crafted=spec.amount_crafted,
                crafting_focus=spec.crafting_focus,
                item_value=final_iv,
                ingredients=spec.ingredients,
            )
        final_recipes.append(spec)
    return final_recipes
