"""Catalog synchronization use-case orchestrating dumps, parsing, and persistence."""

from dataclasses import dataclass
from typing import Any, Protocol

from app.core.catalog_parser import parse_items_json, parse_world_txt
from app.repositories.catalog_repo import CatalogRepository


class DumpsFetcherProtocol(Protocol):
    """Protocol for fetching raw ``ao-bin-dumps`` payloads."""

    async def fetch_items_json(self) -> list[dict[str, Any]]: ...

    async def fetch_world_txt(self) -> str: ...


@dataclass(frozen=True, slots=True)
class CatalogSyncResult:
    """Counts of upserted catalog reference rows."""

    items_upserted: int
    locations_upserted: int


class CatalogService:
    """Idempotently syncs ``items`` and ``locations`` from ``ao-bin-dumps``."""

    def __init__(self, repo: CatalogRepository, fetcher: DumpsFetcherProtocol) -> None:
        self._repo = repo
        self._fetcher = fetcher

    async def sync_all(self) -> CatalogSyncResult:
        """Fetch, parse, and upsert both items and locations with bounded peak RAM."""
        raw_items = await self._fetcher.fetch_items_json()
        items = parse_items_json(raw_items)
        del raw_items

        raw_world = await self._fetcher.fetch_world_txt()
        locations = parse_world_txt(raw_world)
        del raw_world

        items_count = await self._repo.upsert_items(items)
        locations_count = await self._repo.upsert_locations(locations)
        return CatalogSyncResult(
            items_upserted=items_count,
            locations_upserted=locations_count,
        )
