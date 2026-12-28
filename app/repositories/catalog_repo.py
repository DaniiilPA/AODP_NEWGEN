"""PostgreSQL repository for ``items`` and ``locations`` catalog tables."""

import logging
from collections.abc import Sequence

from sqlalchemy import func, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.catalog_parser import CatalogItemRecord, CatalogLocationRecord, parse_item_search_query
from app.db.models.catalog import Item, Location

logger = logging.getLogger(__name__)
DEFAULT_CHUNK_SIZE = 500


class CatalogRepository:
    """Idempotent batched UPSERTs and lookups for catalog reference tables."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def commit(self) -> None:
        """Commit the active transaction so subsequent long I/O holds no DB locks."""
        if self._session.in_transaction():
            await self._session.commit()

    async def upsert_items(
        self,
        items: Sequence[CatalogItemRecord],
        *,
        chunk_size: int = DEFAULT_CHUNK_SIZE,
    ) -> int:
        """Upsert items in bounded chunks, deduplicating by ``unique_name``."""
        if not items:
            return 0

        deduped_by_name: dict[str, CatalogItemRecord] = {item.unique_name: item for item in items}
        deduped_by_index: list[CatalogItemRecord] = []
        seen_indices: set[int] = set()
        for record in deduped_by_name.values():
            albion_idx = record.albion_index
            if albion_idx is not None:
                if albion_idx in seen_indices:
                    logger.warning(
                        "Duplicate albion_index=%d encountered for item '%s'; storing NULL to preserve uniqueness.",
                        albion_idx,
                        record.unique_name,
                    )
                    record = CatalogItemRecord(
                        unique_name=record.unique_name,
                        albion_index=None,
                        name_en=record.name_en,
                        name_ru=record.name_ru,
                        tier=record.tier,
                        enchant=record.enchant,
                        category=record.category,
                    )
                else:
                    seen_indices.add(albion_idx)
            deduped_by_index.append(record)

        # Release any existing rows holding an albion_index being reassigned to a different
        # unique_name so index swaps/shifts across Albion patches never trigger UniqueViolationError.
        incoming_owner: dict[int, str] = {
            record.albion_index: record.unique_name for record in deduped_by_index if record.albion_index is not None
        }
        if incoming_owner:
            incoming_indices = list(incoming_owner.keys())
            names_to_clear: list[str] = []
            for start in range(0, len(incoming_indices), chunk_size):
                idx_chunk = incoming_indices[start : start + chunk_size]
                existing_rows = await self._session.execute(
                    select(Item.unique_name, Item.albion_index).where(Item.albion_index.in_(idx_chunk))
                )
                for existing_name, existing_idx in existing_rows.all():
                    if existing_idx is not None and incoming_owner.get(existing_idx) != existing_name:
                        names_to_clear.append(existing_name)

            for start in range(0, len(names_to_clear), chunk_size):
                clear_chunk = names_to_clear[start : start + chunk_size]
                await self._session.execute(
                    update(Item).where(Item.unique_name.in_(clear_chunk)).values(albion_index=None)
                )

        for start in range(0, len(deduped_by_index), chunk_size):
            batch = deduped_by_index[start : start + chunk_size]
            rows = [
                {
                    "unique_name": record.unique_name,
                    "albion_index": record.albion_index,
                    "name_en": record.name_en,
                    "name_ru": record.name_ru,
                    "tier": record.tier,
                    "enchant": record.enchant,
                    "category": record.category,
                }
                for record in batch
            ]
            stmt = pg_insert(Item).values(rows)
            stmt = stmt.on_conflict_do_update(
                index_elements=[Item.unique_name],
                set_={
                    "albion_index": stmt.excluded.albion_index,
                    "name_en": stmt.excluded.name_en,
                    "name_ru": stmt.excluded.name_ru,
                    "tier": stmt.excluded.tier,
                    "enchant": stmt.excluded.enchant,
                    "category": stmt.excluded.category,
                    "updated_at": func.now(),
                },
            )
            await self._session.execute(stmt)
        await self._session.flush()
        return len(deduped_by_index)

    async def upsert_locations(
        self,
        locations: Sequence[CatalogLocationRecord],
        *,
        chunk_size: int = DEFAULT_CHUNK_SIZE,
    ) -> int:
        """Upsert locations in bounded chunks, deduplicating by ``location_id``."""
        if not locations:
            return 0

        deduped = list({loc.location_id: loc for loc in locations}.values())
        for start in range(0, len(deduped), chunk_size):
            batch = deduped[start : start + chunk_size]
            rows = [
                {
                    "location_id": loc.location_id,
                    "name": loc.name,
                    "is_black_market": loc.is_black_market,
                }
                for loc in batch
            ]
            stmt = pg_insert(Location).values(rows)
            stmt = stmt.on_conflict_do_update(
                index_elements=[Location.location_id],
                set_={
                    "name": stmt.excluded.name,
                    "is_black_market": stmt.excluded.is_black_market,
                },
            )
            await self._session.execute(stmt)
        await self._session.flush()
        return len(deduped)

    async def get_item_by_unique_name(self, unique_name: str) -> Item | None:
        """Fetch an item by its ``unique_name`` primary key."""
        result = await self._session.execute(select(Item).where(Item.unique_name == unique_name))
        return result.scalar_one_or_none()

    async def get_location_by_id(self, location_id: str) -> Location | None:
        """Fetch a location by its string ``location_id`` primary key."""
        result = await self._session.execute(select(Location).where(Location.location_id == location_id))
        return result.scalar_one_or_none()

    async def get_unique_names_by_albion_indices(self, indices: Sequence[int]) -> dict[int, str]:
        """Resolve numeric ``AlbionId`` values to canonical ``unique_name`` strings."""
        unique_indices = list(set(indices))
        if not unique_indices:
            return {}
        result = await self._session.execute(
            select(Item.albion_index, Item.unique_name).where(Item.albion_index.in_(unique_indices))
        )
        return {albion_idx: name for albion_idx, name in result.all() if albion_idx is not None}

    async def get_items_by_unique_names(self, unique_names: Sequence[str]) -> dict[str, Item]:
        """Fetch catalog items keyed by ``unique_name`` in bounded chunks."""
        names = list(set(unique_names))
        if not names:
            return {}
        result: dict[str, Item] = {}
        for start in range(0, len(names), DEFAULT_CHUNK_SIZE):
            chunk = names[start : start + DEFAULT_CHUNK_SIZE]
            rows = (await self._session.execute(select(Item).where(Item.unique_name.in_(chunk)))).scalars().all()
            for row in rows:
                result[row.unique_name] = row
        return result

    async def get_locations_by_ids(self, location_ids: Sequence[str]) -> dict[str, Location]:
        """Fetch catalog locations keyed by string ``location_id``."""
        ids = list(set(location_ids))
        if not ids:
            return {}
        rows = (await self._session.execute(select(Location).where(Location.location_id.in_(ids)))).scalars().all()
        return {row.location_id: row for row in rows}

    async def search_items(
        self,
        query: str,
        *,
        limit: int = 10,
        base_only: bool = False,
        min_tier: int | None = None,
    ) -> list[Item]:
        """Word-wise case-insensitive search supporting tier/enchant tokens like ``6.2`` or ``@3``."""
        parsed = parse_item_search_query(query)
        if not parsed.words and parsed.tier is None and parsed.enchant is None:
            return []
        filters = []
        if parsed.tier is not None:
            filters.append(Item.tier == parsed.tier)
        if min_tier is not None:
            filters.append(Item.tier >= min_tier)
        if parsed.enchant is not None:
            filters.append(Item.enchant == parsed.enchant)
        elif base_only and not any("@" in word for word in parsed.words):
            filters.append(Item.enchant == 0)
        for word in parsed.words:
            escaped = word.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            pattern = f"%{escaped}%"
            filters.append(
                or_(
                    Item.unique_name.ilike(pattern, escape="\\"),
                    Item.name_ru.ilike(pattern, escape="\\"),
                    Item.name_en.ilike(pattern, escape="\\"),
                )
            )
        stmt = (
            select(Item)
            .where(*filters)
            .order_by(Item.tier.asc().nulls_last(), Item.enchant.asc().nulls_last(), Item.unique_name.asc())
            .limit(limit)
        )
        return list((await self._session.execute(stmt)).scalars().all())

    async def count_items(self) -> int:
        """Return total number of rows in ``items``."""
        result = await self._session.execute(select(func.count()).select_from(Item))
        return int(result.scalar_one())

    async def count_locations(self) -> int:
        """Return total number of rows in ``locations``."""
        result = await self._session.execute(select(func.count()).select_from(Location))
        return int(result.scalar_one())
