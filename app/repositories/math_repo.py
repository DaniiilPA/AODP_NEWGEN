"""PostgreSQL repository for math engine recipes (Stage 7.1) and pricing/runs (Stage 7.2+)."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.math_engine.types import CraftRecipeSpec, IngredientNeed
from app.db.models.math import CraftingRecipe

DEFAULT_RECIPE_CHUNK_SIZE = 200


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
    """Idempotent batched UPSERTs and lookups for ``crafting_recipes``."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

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
