"""Catalog synchronization use-case orchestrating dumps, parsing, and persistence."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol

from app.core.catalog_parser import parse_items_json, parse_world_txt
from app.core.math_engine.types import CraftRecipeSpec
from app.repositories.catalog_repo import CatalogRepository
from app.repositories.math_repo import MathRepository


class DumpsFetcherProtocol(Protocol):
    """Protocol for fetching raw ``ao-bin-dumps`` payloads."""

    async def fetch_items_json(self) -> list[dict[str, Any]]: ...

    async def fetch_world_txt(self) -> str: ...


class RecipeFetcherProtocol(Protocol):
    """Optional protocol extension for streaming ``items.xml`` recipes."""

    async def fetch_items_xml_recipes(self) -> list[CraftRecipeSpec]: ...


@dataclass(frozen=True, slots=True)
class CatalogSyncResult:
    """Counts of upserted catalog and recipe reference rows."""

    items_upserted: int
    locations_upserted: int
    recipes_upserted: int = 0


class CatalogService:
    """Idempotently syncs ``items``, ``locations``, and ``crafting_recipes`` from ``ao-bin-dumps``."""

    def __init__(
        self,
        repo: CatalogRepository,
        fetcher: DumpsFetcherProtocol,
        *,
        math_repo: MathRepository | None = None,
    ) -> None:
        self._repo = repo
        self._fetcher = fetcher
        self._math_repo = math_repo

    async def sync_recipes(self) -> int:
        """Stream ``items.xml`` and upsert extracted crafting recipes."""
        if self._math_repo is None:
            return 0
        fetch_recipes = getattr(self._fetcher, "fetch_items_xml_recipes", None)
        if fetch_recipes is None:
            return 0
        recipes: list[CraftRecipeSpec] = await fetch_recipes()
        return await self._math_repo.upsert_recipes(recipes)

    async def sync_all(
        self,
        *,
        include_catalog: bool = True,
        include_recipes: bool = True,
    ) -> CatalogSyncResult:
        """Fetch, parse, and upsert catalog items, locations, and recipes with bounded peak RAM."""
        items_count = 0
        locations_count = 0
        if include_catalog:
            raw_items = await self._fetcher.fetch_items_json()
            items = parse_items_json(raw_items)
            del raw_items

            raw_world = await self._fetcher.fetch_world_txt()
            locations = parse_world_txt(raw_world)
            del raw_world

            items_count = await self._repo.upsert_items(items)
            locations_count = await self._repo.upsert_locations(locations)
            del items
            del locations
            if include_recipes:
                await self._repo.commit()

        recipes_count = await self.sync_recipes() if include_recipes else 0
        return CatalogSyncResult(
            items_upserted=items_count,
            locations_upserted=locations_count,
            recipes_upserted=recipes_count,
        )
