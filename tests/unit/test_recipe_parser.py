import io

from app.core.math_engine.recipe_parser import parse_items_xml_recipes

SAMPLE_ITEMS_XML = b"""<?xml version="1.0" encoding="utf-8"?>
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
    <craftingrequirements silver="0" amountcrafted="10" craftingfocus="464" time="2.517">
      <craftresource uniquename="T8_MILK" count="36" />
      <craftresource uniquename="T7_MEAT" count="72" />
      <craftresource uniquename="T5_EGG" count="18" />
      <craftresource uniquename="QUESTITEM_TOKEN_AVALON" maxreturnamount="0" count="90" />
    </craftingrequirements>
    <enchantments>
      <enchantment enchantmentlevel="1">
        <craftingrequirements amountcrafted="10" craftingfocus="665" time="2.517">
          <craftresource uniquename="T8_MILK" count="36" />
          <craftresource uniquename="T7_MEAT" count="72" />
          <craftresource uniquename="T5_EGG" count="18" />
          <craftresource uniquename="QUESTITEM_TOKEN_AVALON" maxreturnamount="0" count="90" />
          <craftresource uniquename="T1_FISHSAUCE_LEVEL1" count="90" />
        </craftingrequirements>
      </enchantment>
    </enchantments>
  </consumableitem>
  <equipmentitem uniquename="T5_CAPE" tier="5">
    <craftingrequirements silver="0" craftingfocus="750">
      <craftresource uniquename="T5_CLOTH" count="4" />
      <craftresource uniquename="T5_LEATHER" count="4" />
    </craftingrequirements>
  </equipmentitem>
  <equipmentitem uniquename="T5_CAPEITEM_FW_THETFORD" tier="5">
    <craftingrequirements silver="0" craftingfocus="0">
      <craftresource uniquename="T5_CAPE" count="1" maxreturnamount="0" />
      <craftresource uniquename="T5_CAPEITEM_FW_THETFORD_BP" count="1" maxreturnamount="0" />
      <craftresource uniquename="T1_FACTION_SWAMP_TOKEN_1" count="1" maxreturnamount="0" />
    </craftingrequirements>
    <enchantments>
      <enchantment enchantmentlevel="1">
        <craftingrequirements silver="0" craftingfocus="0">
          <craftresource uniquename="T5_CAPE" enchantmentlevel="1" count="1" maxreturnamount="0" />
          <craftresource uniquename="T5_CAPEITEM_FW_THETFORD_BP" count="1" maxreturnamount="0" />
          <craftresource uniquename="T1_FACTION_SWAMP_TOKEN_1" count="1" maxreturnamount="0" />
        </craftingrequirements>
      </enchantment>
    </enchantments>
  </equipmentitem>
  <simpleitem uniquename="T5_CAPEITEM_FW_THETFORD_BP" itemvalue="64" tier="5" />
  <simpleitem uniquename="T1_FACTION_SWAMP_TOKEN_1" itemvalue="100" tier="1" />
  <mountskin uniquename="SKIN_UNLISTED_TAG"><nested /></mountskin>
  <weapon uniquename="T6_2H_BOW" tier="6">
    <craftingrequirements craftingfocus="100">
      <craftresource uniquename="T6_PLANKS" count="32" />
    </craftingrequirements>
  </weapon>
</items>
"""


def test_parse_items_xml_recipes_extracts_food_sauce_capes_and_returnable_flags() -> None:
    recipes = parse_items_xml_recipes(io.BytesIO(SAMPLE_ITEMS_XML))
    by_id = {r.item_id: r for r in recipes}

    # Weapons and crest blueprints are ignored
    assert "T6_2H_BOW" not in by_id
    assert "T5_CAPEITEM_FW_THETFORD_BP" not in by_id

    # Fish sauce forces returnable=False (0% RRR in Albion)
    sauce1 = by_id["T1_FISHSAUCE_LEVEL1"]
    assert sauce1.category == "sauce"
    assert sauce1.amount_crafted == 1
    assert all(ing.returnable is False for ing in sauce1.ingredients)

    # Avalonian omelette .0 and .1
    om0 = by_id["T7_MEAL_OMELETTE_AVALON"]
    assert om0.category == "food"
    assert om0.tier == 7
    assert om0.enchant == 0
    assert om0.amount_crafted == 10
    assert om0.crafting_focus == 464
    assert om0.item_value == 1080  # (36*40 + 72*40 + 18*40 + 90*64) // 10

    om1 = by_id["T7_MEAL_OMELETTE_AVALON@1"]
    assert om1.enchant == 1
    assert om1.crafting_focus == 665
    ing_map = {ing.item_id: ing for ing in om1.ingredients}
    assert ing_map["T7_MEAT"].returnable is True
    assert ing_map["T1_FISHSAUCE_LEVEL1"].returnable is True
    assert ing_map["QUESTITEM_TOKEN_AVALON"].returnable is False

    # Base cape and faction cape (item_value backfilled across split before/after ingredients)
    assert by_id["T5_CAPE"].category == "base_cape"
    thetford = by_id["T5_CAPEITEM_FW_THETFORD"]
    assert thetford.category == "cape"
    assert thetford.item_value == 164  # 64 (BP) + 100 (heart) both appearing after recipe
    assert all(ing.returnable is False for ing in thetford.ingredients)

    # Enchanted faction cape preserves craftresource enchantmentlevel="1" -> T5_CAPE@1
    thetford1 = by_id["T5_CAPEITEM_FW_THETFORD@1"]
    assert thetford1.enchant == 1
    assert any(ing.item_id == "T5_CAPE@1" for ing in thetford1.ingredients)

    # Split before/after ingredient item_value backfill when one ingredient is before and one after
    split_xml = b"""<?xml version="1.0" encoding="utf-8"?>
    <items>
      <simpleitem uniquename="T7_MEAT" itemvalue="40" tier="7" />
      <consumableitem uniquename="T7_MEAL_SPLIT" tier="7">
        <craftingrequirements amountcrafted="10" craftingfocus="100">
          <craftresource uniquename="T7_MEAT" count="10" />
          <craftresource uniquename="T8_MILK" count="10" />
        </craftingrequirements>
      </consumableitem>
      <simpleitem uniquename="T8_MILK" itemvalue="60" tier="8" />
    </items>
    """
    split_recipes = parse_items_xml_recipes(io.BytesIO(split_xml))
    assert len(split_recipes) == 1
    assert split_recipes[0].item_value == 100  # (10*40 + 10*60) // 10 = 100, not truncated 40


def test_parse_items_xml_recursively_derives_sauce_and_enchanted_meal_item_value() -> None:
    xml_data = b"""<?xml version="1.0" encoding="utf-8"?>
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
      <simpleitem uniquename="T3_FLOUR" itemvalue="0" tier="3">
        <craftingrequirements amountcrafted="1">
          <craftresource uniquename="T3_WHEAT" count="1" />
        </craftingrequirements>
      </simpleitem>
      <consumableitem uniquename="T7_MEAL_OMELETTE_AVALON" itemvalue="1080" tier="7">
        <craftingrequirements amountcrafted="10" craftingfocus="464">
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
      <consumableitem uniquename="T4_MEAL_PIE" tier="4">
        <craftingrequirements amountcrafted="10" craftingfocus="100">
          <craftresource uniquename="T3_FLOUR" count="10" />
        </craftingrequirements>
      </consumableitem>
      <simpleitem uniquename="T1_FISHCHOPS" itemvalue="16" tier="1" />
      <simpleitem uniquename="T1_SEAWEED" itemvalue="16" tier="1" />
      <simpleitem uniquename="T3_WHEAT" itemvalue="40" tier="3" />
    </items>
    """
    recipes = {r.item_id: r for r in parse_items_xml_recipes(io.BytesIO(xml_data))}

    # Sauce derives 15*16 + 1*16 = 256 even though XML had itemvalue="0" and raw mats appeared after
    assert recipes["T1_FISHSAUCE_LEVEL1"].item_value == 256
    # .0 keeps explicit itemvalue=1080
    assert recipes["T7_MEAL_OMELETTE_AVALON"].item_value == 1080
    # .1 MUST NOT blindly inherit .0's 1080; it derives (10800 + 90*256) // 10 = 3384
    assert recipes["T7_MEAL_OMELETTE_AVALON@1"].item_value == 3384
    # Intermediate non-recipe craft (T3_FLOUR from T3_WHEAT=40) propagates to T4_MEAL_PIE
    assert recipes["T4_MEAL_PIE"].item_value == 40
