"""Stage 7.1 integration regressions: crafting_recipes UPSERT, listing, and catalog sync."""

from __future__ import annotations

import io
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.math_engine.recipe_parser import parse_items_xml_recipes
from app.core.math_engine.types import CraftRecipeSpec
from app.repositories.catalog_repo import CatalogRepository
from app.repositories.math_repo import MathRepository
from app.services.catalog_service import CatalogService

pytestmark = pytest.mark.integration

_SAMPLE_XML = b"""<?xml version="1.0" encoding="utf-8"?>
<items>
  <simpleitem uniquename="T8_MILK" itemvalue="40" tier="8" />
  <simpleitem uniquename="T7_MEAT" itemvalue="40" tier="7" />
  <simpleitem uniquename="T5_EGG" itemvalue="40" tier="5" />
  <simpleitem uniquename="QUESTITEM_TOKEN_AVALON" itemvalue="64" tier="6" />
  <simpleitem uniquename="T1_FISHSAUCE_LEVEL1" itemvalue="0" tier="1">
    <craftingrequirements time="0.02">
      <craftresource uniquename="T1_FISHCHOPS" count="15" />
      <craftresource uniquename="T1_SEAWEED" count="1" />
    </craftingrequirements>
  </simpleitem>
  <consumableitem uniquename="T7_MEAL_OMELETTE_AVALON" tier="7">
    <craftingrequirements silver="0" amountcrafted="10" craftingfocus="464">
      <craftresource uniquename="T8_MILK" count="36" />
      <craftresource uniquename="T7_MEAT" count="72" />
      <craftresource uniquename="T5_EGG" count="18" />
      <craftresource uniquename="QUESTITEM_TOKEN_AVALON" maxreturnamount="0" count="90" />
    </craftingrequirements>
    <enchantments>
      <enchantment enchantmentlevel="1">
        <craftingrequirements amountcrafted="10" craftingfocus="665">
          <craftresource uniquename="T8_MILK" count="36" />
          <craftresource uniquename="T7_MEAT" count="72" />
          <craftresource uniquename="T5_EGG" count="18" />
          <craftresource uniquename="QUESTITEM_TOKEN_AVALON" maxreturnamount="0" count="90" />
          <craftresource uniquename="T1_FISHSAUCE_LEVEL1" count="90" />
        </craftingrequirements>
      </enchantment>
    </enchantments>
  </consumableitem>
</items>
"""


class FakeFullDumpsFetcher:
    def __init__(self, xml_bytes: bytes) -> None:
        self._xml_bytes = xml_bytes

    async def fetch_items_json(self) -> list[dict[str, Any]]:
        return [{"Index": "1", "UniqueName": "T7_MEAL_OMELETTE_AVALON"}]

    async def fetch_world_txt(self) -> str:
        return "3003: Black Market"

    async def fetch_items_xml_recipes(self) -> list[CraftRecipeSpec]:
        return parse_items_xml_recipes(io.BytesIO(self._xml_bytes))


async def test_crafting_recipes_sync_is_idempotent_and_queryable(db_session: AsyncSession) -> None:
    catalog_repo = CatalogRepository(db_session)
    math_repo = MathRepository(db_session)
    service = CatalogService(catalog_repo, FakeFullDumpsFetcher(_SAMPLE_XML), math_repo=math_repo)

    first = await service.sync_all()
    assert first.items_upserted == 1
    assert first.locations_upserted == 1
    assert first.recipes_upserted == 3
    assert await math_repo.count_recipes() == 3
    assert await math_repo.count_recipes(category="food") == 2

    om1 = await math_repo.get_recipe("T7_MEAL_OMELETTE_AVALON@1")
    assert om1 is not None
    assert om1.amount_crafted == 10
    assert om1.item_value == 1080
    ing_by_id = {ing.item_id: ing for ing in om1.ingredients}
    assert ing_by_id["T1_FISHSAUCE_LEVEL1"].returnable is True
    assert ing_by_id["QUESTITEM_TOKEN_AVALON"].returnable is False

    # Recipes-only re-sync updates in place without touching catalog
    second = await service.sync_all(include_catalog=False, include_recipes=True)
    assert second.items_upserted == 0
    assert second.locations_upserted == 0
    assert second.recipes_upserted == 3
    assert await math_repo.count_recipes() == 3

    food_t7 = await math_repo.list_recipes(category="food", tiers=[7])
    assert [r.item_id for r in food_t7] == ["T7_MEAL_OMELETTE_AVALON", "T7_MEAL_OMELETTE_AVALON@1"]
