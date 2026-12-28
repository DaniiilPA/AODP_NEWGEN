"""Pure parsing helpers for ``ao-bin-dumps`` ``items.json`` and ``world.txt``.

This module lives in ``app/core/`` and performs zero I/O or database calls.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

_TIER_PREFIX_RE = re.compile(r"^T([1-8])_(.+)$")
_QUERY_TIER_ENCHANT_RE = re.compile(r"^[TТ]?([1-8])(?:\.|@)([0-4])$", re.IGNORECASE)
_QUERY_TIER_ONLY_RE = re.compile(r"^[TТ]([1-8])$", re.IGNORECASE)
_QUERY_BARE_TIER_RE = re.compile(r"^([4-8])$")
_QUERY_ENCHANT_ONLY_RE = re.compile(r"^@([0-4])$")
_MAX_PG_SMALLINT = 32_767
_MAX_PG_INTEGER = 2_147_483_647
BLACK_MARKET_LOCATION_ID = "3003"


@dataclass(frozen=True, slots=True)
class ParsedItemQuery:
    """Structured search query extracted from free-form player input."""

    words: tuple[str, ...]
    tier: int | None = None
    enchant: int | None = None


def parse_item_search_query(query: str) -> ParsedItemQuery:
    """Extract optional tier/enchant tokens (``6.2``, ``T6.2``, ``@2``, ``T6``, or bare ``4..8``) from a query.

    Raw Albion IDs containing ``_`` (e.g., ``T6_ARMOR_PLATE_HELL@3``) are kept verbatim in ``words``.
    Bare single-digit tiers ``4..8`` are recognized when paired with other search terms
    (e.g., ``демоническая броня 6`` or ``омлет 7``), without hijacking ``1..3`` (e.g., ``соус 1``).
    """
    raw_tokens = query.strip().split()
    words: list[str] = []
    tier: int | None = None
    enchant: int | None = None
    allow_bare_tier = len(raw_tokens) >= 2
    for token in raw_tokens:
        if "_" in token:
            words.append(token)
            continue
        m_both = _QUERY_TIER_ENCHANT_RE.match(token)
        if m_both:
            tier = int(m_both.group(1))
            enchant = int(m_both.group(2))
            continue
        m_tier = _QUERY_TIER_ONLY_RE.match(token)
        if m_tier:
            tier = int(m_tier.group(1))
            continue
        if allow_bare_tier and tier is None:
            m_bare = _QUERY_BARE_TIER_RE.match(token)
            if m_bare:
                tier = int(m_bare.group(1))
                continue
        m_ench = _QUERY_ENCHANT_ONLY_RE.match(token)
        if m_ench:
            enchant = int(m_ench.group(1))
            continue
        words.append(token)
    return ParsedItemQuery(words=tuple(words), tier=tier, enchant=enchant)


@dataclass(frozen=True, slots=True)
class CatalogItemRecord:
    """Normalized item record extracted from ``items.json``."""

    unique_name: str
    albion_index: int | None
    name_en: str | None
    name_ru: str | None
    tier: int | None
    enchant: int
    category: str | None


@dataclass(frozen=True, slots=True)
class CatalogLocationRecord:
    """Normalized location record extracted from ``world.txt``."""

    location_id: str
    name: str
    is_black_market: bool


def parse_item_metadata(unique_name: str) -> tuple[int | None, int, str | None]:
    """Derive ``(tier, enchant, category)`` from an Albion ``UniqueName``.

    Examples:
        - ``"T5_RELIC"`` -> ``(5, 0, "RELIC")``
        - ``"T6_ARMOR_PLATE_HELL@3"`` -> ``(6, 3, "ARMOR")``
        - ``"UNIQUE_HIDEOUT"`` -> ``(None, 0, "UNIQUE")``
    """
    base_name = unique_name
    enchant = 0
    if "@" in unique_name:
        base_part, enchant_part = unique_name.rsplit("@", 1)
        if enchant_part.isascii() and enchant_part.isdigit():
            parsed_enchant = int(enchant_part)
            if parsed_enchant <= _MAX_PG_SMALLINT:
                base_name = base_part
                enchant = parsed_enchant

    tier: int | None = None
    remainder = base_name
    match = _TIER_PREFIX_RE.match(base_name)
    if match:
        tier = int(match.group(1))
        remainder = match.group(2)

    category_token = remainder.split("_", 1)[0].strip() if remainder else ""
    category = category_token[:64] if category_token else None
    return tier, enchant, category


def _parse_albion_index(raw_index: Any) -> int | None:
    if raw_index is None or isinstance(raw_index, bool):
        return None
    if isinstance(raw_index, int):
        return raw_index if 0 <= raw_index <= _MAX_PG_INTEGER else None
    if isinstance(raw_index, str):
        stripped = raw_index.strip()
        if stripped.isascii() and stripped.isdigit():
            parsed = int(stripped)
            return parsed if parsed <= _MAX_PG_INTEGER else None
    return None


def _clean_localized_name(localized: Any, locale_key: str) -> str | None:
    if not isinstance(localized, dict):
        return None
    value = localized.get(locale_key)
    if not isinstance(value, str):
        return None
    stripped = value.strip()
    return stripped or None


def parse_items_json(raw_items: list[dict[str, Any]]) -> list[CatalogItemRecord]:
    """Parse ``ao-bin-dumps/formatted/items.json`` entries into normalized records.

    Duplicate ``UniqueName`` entries are deduplicated (last entry wins), and
    malformed entries missing a non-empty ``UniqueName`` are skipped.
    """
    deduped: dict[str, CatalogItemRecord] = {}
    for entry in raw_items:
        if not isinstance(entry, dict):
            continue
        raw_unique = entry.get("UniqueName")
        if not isinstance(raw_unique, str):
            continue
        unique_name = raw_unique.strip()
        if not unique_name or len(unique_name) > 128:
            continue

        albion_index = _parse_albion_index(entry.get("Index"))
        localized = entry.get("LocalizedNames")
        name_en = _clean_localized_name(localized, "EN-US")
        name_ru = _clean_localized_name(localized, "RU-RU")
        tier, enchant, category = parse_item_metadata(unique_name)

        deduped[unique_name] = CatalogItemRecord(
            unique_name=unique_name,
            albion_index=albion_index,
            name_en=name_en,
            name_ru=name_ru,
            tier=tier,
            enchant=enchant,
            category=category,
        )
    return list(deduped.values())


def parse_world_txt(raw_text: str) -> list[CatalogLocationRecord]:
    """Parse ``ao-bin-dumps/formatted/world.txt`` lines into location records.

    Preserves leading zeros on ``location_id`` (e.g., ``"0007"``) and allows
    duplicate display names across distinct location IDs.
    """
    deduped: dict[str, CatalogLocationRecord] = {}
    for line in raw_text.splitlines():
        stripped = line.strip()
        if not stripped or ":" not in stripped:
            continue
        raw_id, raw_name = stripped.split(":", 1)
        location_id = raw_id.strip()
        name = raw_name.strip()
        if not location_id or not name or len(location_id) > 64 or len(name) > 128:
            continue
        deduped[location_id] = CatalogLocationRecord(
            location_id=location_id,
            name=name,
            is_black_market=(location_id == BLACK_MARKET_LOCATION_ID),
        )
    return list(deduped.values())
