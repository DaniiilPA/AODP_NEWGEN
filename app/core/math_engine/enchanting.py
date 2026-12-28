"""Pure enchanting cost calculator across all 4 Albion artifact slot groups (96/192/288/384)."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal

from app.core.math_engine.economics import calculate_roi_pct, net_sell_revenue
from app.core.math_engine.types import ComponentPriceQuote, MarketTaxConfig

ENCHANT_SLOT_COUNTS: tuple[int, ...] = (96, 192, 288, 384)
_MATERIAL_SUFFIX: Mapping[int, str] = {1: "RUNE", 2: "SOUL", 3: "RELIC"}
_ENCHANTABLE_PREFIX_RE = re.compile(r"^T[4-8]_(2H|MAIN|OFF|HEAD|ARMOR|SHOES|BAG|CAPEITEM|CAPE)(?:_|$)")
_NON_ENCHANTABLE_TOKENS: tuple[str, ...] = (
    "_ARTEFACT_",
    "_TOOL_",
    "_GATHERER_",
    "_FURNITUREITEM_",
    "_MOUNT_",
    "_JOURNAL_",
    "_VANITY_",
    "_SKIN_",
    "_TROPHY_",
    "_TOKEN_",
)
_SLOT_BY_PREFIX: Mapping[str, int] = {
    "2H": 384,
    "MAIN": 288,
    "ARMOR": 192,
    "BAG": 192,
    "HEAD": 96,
    "SHOES": 96,
    "OFF": 96,
    "CAPEITEM": 96,
    "CAPE": 96,
}


def enchant_material_item_id(tier: int, target_enchant: int) -> str:
    """Return rune/soul/relic item ID for enchanting to ``target_enchant`` (1, 2, or 3)."""
    if tier < 4 or tier > 8:
        raise ValueError(f"Enchanting supports tiers 4..8, got {tier}")
    suffix = _MATERIAL_SUFFIX.get(target_enchant)
    if suffix is None:
        raise ValueError(f"Unsupported target enchant level: {target_enchant}")
    return f"T{tier}_{suffix}"


def detect_enchant_slot(unique_name: str) -> int | None:
    """Infer artifact count (``96``, ``192``, ``288``, ``384``) from an Albion ``unique_name``."""
    base = unique_name.strip().split("@", 1)[0].upper()
    if base.endswith("_BP") or any(token in base for token in _NON_ENCHANTABLE_TOKENS):
        return None
    match = _ENCHANTABLE_PREFIX_RE.match(base)
    if match is None:
        return None
    return _SLOT_BY_PREFIX.get(match.group(1))


@dataclass(frozen=True, slots=True)
class EnchantStepEvaluation:
    """Cost and market comparison for one enchant transition (``0->1``, ``1->2``, ``2->3``, ``0->2``, ``1->3``, ``0->3``)."""

    from_enchant: int
    to_enchant: int
    materials_cost: int | None
    start_item_price: int | None
    total_cost: int | None
    target_market_price: int | None
    net_sell_revenue: int | None
    profit_vs_market: int | None
    roi_pct: Decimal | None
    savings_vs_buying_target: int | None
    missing_items: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class EnchantingEvaluation:
    """Complete enchanting table for a given tier, slot artifact count, and base/market prices."""

    tier: int
    artifact_count: int
    rune_item_id: str
    soul_item_id: str
    relic_item_id: str
    steps: tuple[EnchantStepEvaluation, ...]


def _effective_price(prices: Mapping[str, ComponentPriceQuote], item_id: str) -> int | None:
    quote = prices.get(item_id)
    if quote is None or quote.is_missing or quote.effective_buy_price is None or quote.effective_buy_price <= 0:
        return None
    return quote.effective_buy_price


def evaluate_enchanting(
    tier: int,
    artifact_count: int,
    *,
    item_prices_by_enchant: Mapping[int, int | None],
    material_prices: Mapping[str, ComponentPriceQuote],
    tax: MarketTaxConfig,
    sell_tax_mode: str = "sell_order",
    target_prices_by_enchant: Mapping[int, int | None] | None = None,
) -> EnchantingEvaluation:
    """Compute enchanting costs for ``0->1``, ``1->2``, ``2->3``, ``0->2``, and ``0->3``.

    ``item_prices_by_enchant`` maps enchant level ``0..3`` to known start/buy prices.
    ``target_prices_by_enchant`` optionally provides distinct sell prices (e.g., Black Market
    buy orders when ``sell_tax_mode == "bm_fast_sell"``); defaults to ``item_prices_by_enchant``.
    """
    if tier < 4 or tier > 8:
        raise ValueError(f"Enchanting supports tiers 4..8, got {tier}")
    if artifact_count not in ENCHANT_SLOT_COUNTS:
        raise ValueError(f"artifact_count must be one of {ENCHANT_SLOT_COUNTS}, got {artifact_count}")

    rune_id = enchant_material_item_id(tier, 1)
    soul_id = enchant_material_item_id(tier, 2)
    relic_id = enchant_material_item_id(tier, 3)

    rune_price = _effective_price(material_prices, rune_id)
    soul_price = _effective_price(material_prices, soul_id)
    relic_price = _effective_price(material_prices, relic_id)

    sell_tax_pct = (
        tax.effective_bm_fast_sell_tax_pct if sell_tax_mode == "bm_fast_sell" else tax.effective_sell_order_total_pct
    )
    resolved_targets = target_prices_by_enchant if target_prices_by_enchant is not None else item_prices_by_enchant

    transitions: tuple[tuple[int, int, tuple[tuple[str, int | None], ...]], ...] = (
        (0, 1, ((rune_id, rune_price),)),
        (1, 2, ((soul_id, soul_price),)),
        (2, 3, ((relic_id, relic_price),)),
        (0, 2, ((rune_id, rune_price), (soul_id, soul_price))),
        (1, 3, ((soul_id, soul_price), (relic_id, relic_price))),
        (0, 3, ((rune_id, rune_price), (soul_id, soul_price), (relic_id, relic_price))),
    )

    steps: list[EnchantStepEvaluation] = []
    for src_e, dst_e, mats in transitions:
        missing = tuple(mat_id for mat_id, price in mats if price is None)
        materials_cost = sum(artifact_count * price for _, price in mats if price is not None) if not missing else None

        start_price = item_prices_by_enchant.get(src_e)
        if start_price is not None and start_price <= 0:
            start_price = None

        target_price = resolved_targets.get(dst_e)
        if target_price is not None and target_price <= 0:
            target_price = None

        buy_target_price = item_prices_by_enchant.get(dst_e)
        if buy_target_price is not None and buy_target_price <= 0:
            buy_target_price = None

        total_cost = (
            (start_price + materials_cost) if (start_price is not None and materials_cost is not None) else None
        )
        net_rev = net_sell_revenue(target_price, sell_tax_pct) if target_price is not None else None
        profit = (net_rev - total_cost) if (net_rev is not None and total_cost is not None) else None
        roi = calculate_roi_pct(profit, total_cost) if (profit is not None and total_cost is not None) else None
        savings = (buy_target_price - total_cost) if (buy_target_price is not None and total_cost is not None) else None

        steps.append(
            EnchantStepEvaluation(
                from_enchant=src_e,
                to_enchant=dst_e,
                materials_cost=materials_cost,
                start_item_price=start_price,
                total_cost=total_cost,
                target_market_price=target_price,
                net_sell_revenue=net_rev,
                profit_vs_market=profit,
                roi_pct=roi,
                savings_vs_buying_target=savings,
                missing_items=missing,
            )
        )

    return EnchantingEvaluation(
        tier=tier,
        artifact_count=artifact_count,
        rune_item_id=rune_id,
        soul_item_id=soul_id,
        relic_item_id=relic_id,
        steps=tuple(steps),
    )
