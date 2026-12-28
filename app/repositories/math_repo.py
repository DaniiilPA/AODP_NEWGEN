"""PostgreSQL repository for math engine recipes, overrides, craft runs, and AODP snapshots."""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from sqlalchemy import delete, func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import ValidationError
from app.core.math_engine.types import CraftRecipeSpec, IngredientNeed
from app.db.models.math import AodpPriceSnapshot, CraftingRecipe, CraftRunItem, PriceOverride

DEFAULT_RECIPE_CHUNK_SIZE = 200
DEFAULT_SNAPSHOT_CHUNK_SIZE = 500
_INT64_MAX = 9_223_372_036_854_775_807


@dataclass(frozen=True, slots=True)
class AodpSnapshotWrite:
    """Repository write DTO for upserting an AODP REST snapshot row."""

    item_id: str
    location_id: str
    quality: int
    sell_price_min: int | None
    sell_price_min_at: datetime | None
    buy_price_max: int | None
    buy_price_max_at: datetime | None


def _recipe_to_row(spec: CraftRecipeSpec) -> dict[str, Any]:
    return {
        "item_id": spec.item_id,
        "category": spec.category,
        "tier": spec.tier,
        "enchant": spec.enchant,
        "amount_crafted": spec.amount_crafted,
        "crafting_focus": spec.crafting_focus,
        "item_value": spec.item_value,
        "ingredients_json": [
            {
                "item_id": ing.item_id,
                "count": ing.count,
                "returnable": ing.returnable,
            }
            for ing in spec.ingredients
        ],
    }


def _row_to_recipe(row: CraftingRecipe) -> CraftRecipeSpec:
    ingredients: list[IngredientNeed] = []
    for entry in row.ingredients_json:
        if not isinstance(entry, dict):
            continue
        ing_id = str(entry.get("item_id", "")).strip()
        count = int(entry.get("count", 0))
        returnable = bool(entry.get("returnable", True))
        if ing_id and count > 0:
            ingredients.append(IngredientNeed(item_id=ing_id, count=count, returnable=returnable))
    return CraftRecipeSpec(
        item_id=row.item_id,
        category=row.category,
        tier=int(row.tier),
        enchant=int(row.enchant),
        amount_crafted=int(row.amount_crafted),
        crafting_focus=int(row.crafting_focus),
        item_value=int(row.item_value),
        ingredients=tuple(ingredients),
    )


class MathRepository:
    """PostgreSQL data-access layer for math recipes, overrides, craft runs, and AODP snapshots."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def release_read_transaction(self) -> None:
        """End a read-only transaction so the pooled connection is released before external HTTP I/O."""
        if self._session.in_transaction():
            await self._session.commit()

    # --- Crafting Recipes (Stage 7.1) ---

    async def upsert_recipes(
        self,
        recipes: Sequence[CraftRecipeSpec],
        *,
        chunk_size: int = DEFAULT_RECIPE_CHUNK_SIZE,
    ) -> int:
        """Upsert crafting recipes in bounded chunks, deduplicating by ``item_id``."""
        if not recipes:
            return 0
        deduped = list({spec.item_id: spec for spec in recipes}.values())
        for start in range(0, len(deduped), chunk_size):
            batch = deduped[start : start + chunk_size]
            rows = [_recipe_to_row(spec) for spec in batch]
            stmt = pg_insert(CraftingRecipe).values(rows)
            stmt = stmt.on_conflict_do_update(
                index_elements=[CraftingRecipe.item_id],
                set_={
                    "category": stmt.excluded.category,
                    "tier": stmt.excluded.tier,
                    "enchant": stmt.excluded.enchant,
                    "amount_crafted": stmt.excluded.amount_crafted,
                    "crafting_focus": stmt.excluded.crafting_focus,
                    "item_value": stmt.excluded.item_value,
                    "ingredients_json": stmt.excluded.ingredients_json,
                    "updated_at": func.now(),
                },
            )
            await self._session.execute(stmt)
        await self._session.flush()
        return len(deduped)

    async def list_recipes(
        self,
        *,
        category: str | None = None,
        tiers: Sequence[int] | None = None,
    ) -> list[CraftRecipeSpec]:
        """List stored crafting recipes optionally filtered by ``category`` and ``tiers``."""
        stmt = select(CraftingRecipe)
        if category is not None:
            stmt = stmt.where(CraftingRecipe.category == category)
        if tiers is not None:
            if not tiers:
                return []
            stmt = stmt.where(CraftingRecipe.tier.in_(list(tiers)))
        stmt = stmt.order_by(
            CraftingRecipe.tier.asc(),
            CraftingRecipe.item_id.asc(),
            CraftingRecipe.enchant.asc(),
        )
        rows = (await self._session.execute(stmt)).scalars().all()
        return [_row_to_recipe(row) for row in rows]

    async def get_recipe(self, item_id: str) -> CraftRecipeSpec | None:
        """Fetch a single recipe by ``item_id``."""
        row = (
            await self._session.execute(select(CraftingRecipe).where(CraftingRecipe.item_id == item_id))
        ).scalar_one_or_none()
        return _row_to_recipe(row) if row is not None else None

    async def count_recipes(self, *, category: str | None = None) -> int:
        """Return total count of stored crafting recipes."""
        stmt = select(func.count()).select_from(CraftingRecipe)
        if category is not None:
            stmt = stmt.where(CraftingRecipe.category == category)
        return int((await self._session.execute(stmt)).scalar_one())

    # --- Manual Price Overrides (Stage 7.2) ---

    async def list_overrides(self) -> list[PriceOverride]:
        """List all manual price overrides ordered by most recently updated."""
        stmt = select(PriceOverride).order_by(PriceOverride.updated_at.desc(), PriceOverride.item_id.asc())
        return list((await self._session.execute(stmt)).scalars().all())

    async def get_overrides_for_items(self, item_ids: Sequence[str]) -> list[PriceOverride]:
        """Fetch all overrides matching any ``item_id`` in ``item_ids``."""
        unique_items = sorted({item.strip() for item in item_ids if item.strip()})
        if not unique_items:
            return []
        rows: list[PriceOverride] = []
        for start in range(0, len(unique_items), DEFAULT_SNAPSHOT_CHUNK_SIZE):
            chunk = unique_items[start : start + DEFAULT_SNAPSHOT_CHUNK_SIZE]
            stmt = select(PriceOverride).where(PriceOverride.item_id.in_(chunk))
            rows.extend((await self._session.execute(stmt)).scalars().all())
        return rows

    async def upsert_override(
        self,
        *,
        item_id: str,
        location_id: str = "",
        unit_price: int,
        note: str | None = None,
        updated_by: str | None = None,
    ) -> PriceOverride:
        """Insert or update a manual team price override."""
        clean_item = item_id.strip()
        clean_loc = location_id.strip()
        clean_note = note.strip() if note is not None and note.strip() else None
        clean_author = updated_by.strip()[:64] if updated_by and updated_by.strip() else None
        stmt = pg_insert(PriceOverride).values(
            item_id=clean_item,
            location_id=clean_loc,
            unit_price=unit_price,
            note=clean_note,
            updated_by=clean_author,
        )
        stmt = stmt.on_conflict_do_update(
            index_elements=[PriceOverride.item_id, PriceOverride.location_id],
            set_={
                "unit_price": stmt.excluded.unit_price,
                "note": stmt.excluded.note,
                "updated_by": stmt.excluded.updated_by,
                "updated_at": func.now(),
            },
        )
        await self._session.execute(stmt)
        await self._session.flush()
        row = (
            await self._session.execute(
                select(PriceOverride).where(
                    PriceOverride.item_id == clean_item,
                    PriceOverride.location_id == clean_loc,
                )
            )
        ).scalar_one()
        return row

    async def delete_override(self, *, item_id: str, location_id: str = "") -> bool:
        """Delete one manual price override; returns ``True`` if a row was deleted."""
        stmt = delete(PriceOverride).where(
            PriceOverride.item_id == item_id.strip(),
            PriceOverride.location_id == location_id.strip(),
        )
        result = await self._session.execute(stmt)
        await self._session.flush()
        return bool(int(result.rowcount or 0) > 0)  # type: ignore[attr-defined]

    # --- Live Team Craft Run ('Ходка') (Stage 7.2) ---

    async def list_run_items(self) -> list[CraftRunItem]:
        """List all planned craft-run items ordered oldest-first."""
        stmt = select(CraftRunItem).order_by(CraftRunItem.created_at.asc(), CraftRunItem.id.asc())
        return list((await self._session.execute(stmt)).scalars().all())

    async def get_run_item(self, run_item_id: uuid.UUID) -> CraftRunItem | None:
        """Fetch a single craft-run item by UUID."""
        return await self._session.get(CraftRunItem, run_item_id)

    async def create_run_item(
        self,
        *,
        item_id: str,
        display_name: str,
        tier: int,
        enchant: int,
        faction: str,
        quantity: int,
        quality_bucket: str,
        craft_method: str,
        components_json: Mapping[str, int],
        expected_unit_cost: int,
        expected_unit_sell: int,
        expected_total_profit: int,
        created_by: str | None = None,
    ) -> CraftRunItem:
        """Add an item to the shared live craft run."""
        clean_author = created_by.strip()[:64] if created_by and created_by.strip() else None
        row = CraftRunItem(
            item_id=item_id.strip(),
            display_name=display_name.strip()[:200],
            tier=tier,
            enchant=enchant,
            faction=faction.strip()[:32],
            quantity=quantity,
            quality_bucket=quality_bucket,
            craft_method=craft_method,
            components_json={str(k): int(v) for k, v in components_json.items() if int(v) > 0},
            expected_unit_cost=expected_unit_cost,
            expected_unit_sell=expected_unit_sell,
            expected_total_profit=expected_total_profit,
            is_bought=False,
            is_crafted=False,
            created_by=clean_author,
        )
        self._session.add(row)
        await self._session.flush()
        await self._session.refresh(row)
        return row

    async def update_run_item(
        self,
        row: CraftRunItem,
        *,
        quantity: int | None = None,
        is_bought: bool | None = None,
        is_crafted: bool | None = None,
    ) -> CraftRunItem:
        """Update quantity, bought, or crafted status on an existing craft-run item."""
        if quantity is not None and quantity != row.quantity:
            scaled = (Decimal(row.expected_total_profit) * Decimal(quantity) / Decimal(max(1, row.quantity))).quantize(
                Decimal("1"),
                rounding=ROUND_HALF_UP,
            )
            scaled_int = int(scaled)
            if not (-_INT64_MAX <= scaled_int <= _INT64_MAX):
                raise ValidationError("Scaled expected_total_profit exceeds 64-bit integer bounds.")
            row.quantity = quantity
            row.expected_total_profit = scaled_int
        if is_bought is not None:
            row.is_bought = is_bought
        if is_crafted is not None:
            row.is_crafted = is_crafted
            if is_crafted and is_bought is None:
                row.is_bought = True
        await self._session.flush()
        await self._session.refresh(row)
        return row

    async def delete_run_item(self, run_item_id: uuid.UUID) -> bool:
        """Delete a single craft-run item by UUID."""
        result = await self._session.execute(delete(CraftRunItem).where(CraftRunItem.id == run_item_id))
        await self._session.flush()
        return bool(int(result.rowcount or 0) > 0)  # type: ignore[attr-defined]

    async def clear_run_items(self) -> int:
        """Remove all items from the current craft run."""
        result = await self._session.execute(delete(CraftRunItem))
        await self._session.flush()
        return int(result.rowcount or 0)  # type: ignore[attr-defined]

    # --- Isolated AODP REST Snapshot Cache (Stage 7.2) ---

    async def upsert_aodp_snapshots(
        self,
        entries: Sequence[AodpSnapshotWrite],
        *,
        fetched_at: datetime,
        chunk_size: int = DEFAULT_SNAPSHOT_CHUNK_SIZE,
    ) -> int:
        """Upsert AODP REST price snapshots strictly into ``aodp_price_snapshots``."""
        if not entries:
            return 0
        deduped = sorted(
            {(e.item_id, e.location_id, e.quality): e for e in entries}.values(),
            key=lambda e: (e.item_id, e.location_id, e.quality),
        )
        for start in range(0, len(deduped), chunk_size):
            batch = deduped[start : start + chunk_size]
            rows = [
                {
                    "item_id": e.item_id,
                    "location_id": e.location_id,
                    "quality": e.quality,
                    "sell_price_min": e.sell_price_min,
                    "sell_price_min_at": e.sell_price_min_at,
                    "buy_price_max": e.buy_price_max,
                    "buy_price_max_at": e.buy_price_max_at,
                    "fetched_at": fetched_at,
                }
                for e in batch
            ]
            stmt = pg_insert(AodpPriceSnapshot).values(rows)
            stmt = stmt.on_conflict_do_update(
                index_elements=[
                    AodpPriceSnapshot.item_id,
                    AodpPriceSnapshot.location_id,
                    AodpPriceSnapshot.quality,
                ],
                set_={
                    "sell_price_min": stmt.excluded.sell_price_min,
                    "sell_price_min_at": stmt.excluded.sell_price_min_at,
                    "buy_price_max": stmt.excluded.buy_price_max,
                    "buy_price_max_at": stmt.excluded.buy_price_max_at,
                    "fetched_at": stmt.excluded.fetched_at,
                },
            )
            await self._session.execute(stmt)
        await self._session.flush()
        return len(deduped)

    async def get_aodp_snapshots(
        self,
        *,
        item_ids: Sequence[str],
        location_ids: Sequence[str],
        now: datetime,
        max_age_hours: int = 24,
        quality: int = 1,
    ) -> dict[tuple[str, str], AodpPriceSnapshot]:
        """Fetch fresh cached AODP REST snapshots keyed by ``(item_id, location_id)``."""
        unique_items = sorted({item.strip() for item in item_ids if item.strip()})
        unique_locs = sorted({loc.strip() for loc in location_ids if loc.strip()})
        if not unique_items or not unique_locs:
            return {}

        cutoff = now - timedelta(hours=max_age_hours)
        result: dict[tuple[str, str], AodpPriceSnapshot] = {}
        for start in range(0, len(unique_items), DEFAULT_SNAPSHOT_CHUNK_SIZE):
            chunk = unique_items[start : start + DEFAULT_SNAPSHOT_CHUNK_SIZE]
            stmt = select(AodpPriceSnapshot).where(
                AodpPriceSnapshot.item_id.in_(chunk),
                AodpPriceSnapshot.location_id.in_(unique_locs),
                AodpPriceSnapshot.quality == quality,
                AodpPriceSnapshot.fetched_at >= cutoff,
            )
            for row in (await self._session.execute(stmt)).scalars().all():
                result[(row.item_id, row.location_id)] = row
        return result

    async def get_latest_snapshot_fetch_times(self, item_ids: Sequence[str]) -> dict[str, datetime]:
        """Return latest ``fetched_at`` per ``item_id`` for AODP fallback cooldown enforcement."""
        unique_items = sorted({item.strip() for item in item_ids if item.strip()})
        if not unique_items:
            return {}
        latest: dict[str, datetime] = {}
        for start in range(0, len(unique_items), DEFAULT_SNAPSHOT_CHUNK_SIZE):
            chunk = unique_items[start : start + DEFAULT_SNAPSHOT_CHUNK_SIZE]
            stmt = (
                select(AodpPriceSnapshot.item_id, func.max(AodpPriceSnapshot.fetched_at))
                .where(AodpPriceSnapshot.item_id.in_(chunk))
                .group_by(AodpPriceSnapshot.item_id)
            )
            for item_id, fetched_at in (await self._session.execute(stmt)).all():
                if fetched_at is not None:
                    latest[str(item_id)] = fetched_at
        return latest

    async def cleanup_stale_aodp_snapshots(self, *, ttl_days: int, now: datetime) -> int:
        """Delete AODP REST snapshots older than ``ttl_days`` to keep disk usage bounded."""
        cutoff = now - timedelta(days=ttl_days)
        result = await self._session.execute(delete(AodpPriceSnapshot).where(AodpPriceSnapshot.fetched_at < cutoff))
        await self._session.flush()
        return int(result.rowcount or 0)  # type: ignore[attr-defined]
