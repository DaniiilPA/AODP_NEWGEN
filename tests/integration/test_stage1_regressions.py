from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.repositories.catalog_repo import CatalogRepository
from app.services.catalog_service import CatalogService

pytestmark = pytest.mark.integration


class FakeDumpsFetcher:
    def __init__(self, items: list[dict[str, Any]], world_txt: str) -> None:
        self._items = items
        self._world_txt = world_txt

    async def fetch_items_json(self) -> list[dict[str, Any]]:
        return self._items

    async def fetch_world_txt(self) -> str:
        return self._world_txt


async def test_catalog_sync_is_idempotent_and_resolves_albion_index(db_session: AsyncSession) -> None:
    items_v1 = [
        {
            "Index": "3787",
            "UniqueName": "T6_ARMOR_PLATE_HELL@3",
            "LocalizedNames": {"EN-US": "Master's Demon Armor", "RU-RU": "Демоническая броня"},
        },
        {
            "Index": "2015",
            "UniqueName": "T5_RELIC",
            "LocalizedNames": {"EN-US": "Expert's Relic", "RU-RU": "Реликт"},
        },
    ]
    world_v1 = "\n".join(
        [
            "0007: Thetford Market",
            "3003: Caerleon",
            "3005: Caerleon Market",
            "3013-Auction2: Caerleon Market",
            "CrystalRealm-CrystalLeague-NonLethal: Crystal Arena",
        ]
    )

    repo = CatalogRepository(db_session)
    service = CatalogService(repo, FakeDumpsFetcher(items_v1, world_v1))

    first = await service.sync_all()
    assert first.items_upserted == 2
    assert first.locations_upserted == 5
    assert await repo.count_items() == 2
    assert await repo.count_locations() == 5

    # Leading-zero string location_id & duplicate display name both stored cleanly.
    thetford = await repo.get_location_by_id("0007")
    assert thetford is not None
    assert thetford.name == "Thetford Market"
    bm = await repo.get_location_by_id("3003")
    assert bm is not None and bm.is_black_market is True

    # AlbionId -> unique_name resolution works for Stage 2 HTTP markethistories.ingest.
    resolved = await repo.get_unique_names_by_albion_indices([3787, 2015, 999999])
    assert resolved == {3787: "T6_ARMOR_PLATE_HELL@3", 2015: "T5_RELIC"}

    # Re-sync with updated localization must update in place without duplicating rows.
    items_v2 = [
        {
            "Index": "3787",
            "UniqueName": "T6_ARMOR_PLATE_HELL@3",
            "LocalizedNames": {"EN-US": "Master's Demon Armor v2", "RU-RU": "Демоническая броня v2"},
        },
        {
            "Index": "2015",
            "UniqueName": "T5_RELIC",
            "LocalizedNames": {"EN-US": "Expert's Relic", "RU-RU": "Реликт"},
        },
    ]
    service_v2 = CatalogService(repo, FakeDumpsFetcher(items_v2, world_v1))
    second = await service_v2.sync_all()
    assert second.items_upserted == 2
    assert await repo.count_items() == 2
    assert await repo.count_locations() == 5

    updated_armor = await repo.get_item_by_unique_name("T6_ARMOR_PLATE_HELL@3")
    assert updated_armor is not None
    assert updated_armor.name_en == "Master's Demon Armor v2"

    # Albion patch swapping albion_index between two existing items must succeed without UniqueViolationError.
    items_swapped = [
        {
            "Index": "2015",
            "UniqueName": "T6_ARMOR_PLATE_HELL@3",
            "LocalizedNames": {"EN-US": "Master's Demon Armor v3"},
        },
        {
            "Index": "3787",
            "UniqueName": "T5_RELIC",
            "LocalizedNames": {"EN-US": "Expert's Relic v3"},
        },
    ]
    service_swapped = CatalogService(repo, FakeDumpsFetcher(items_swapped, world_v1))
    await service_swapped.sync_all()

    resolved_after_swap = await repo.get_unique_names_by_albion_indices([2015, 3787])
    assert resolved_after_swap == {2015: "T6_ARMOR_PLATE_HELL@3", 3787: "T5_RELIC"}
