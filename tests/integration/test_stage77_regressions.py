"""Stage 7.7 integration regressions: Cooking smart search & AODP checklist, Overrides localization,
Telegram /ench & /food, Web UI templates/JS parity, root '/' redirect, and Day-0 README.md.
"""

from __future__ import annotations

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from aiogram import Bot
from aiogram.types import Chat, Message, Update
from aiogram.types import User as TgUser
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies import CSRF_COOKIE_NAME
from app.core.catalog_parser import CatalogItemRecord
from app.core.math_engine.cooking import FISH_FILLET_TABLE, SAUCE_SPECS
from app.core.math_engine.types import CraftRecipeSpec, IngredientNeed
from app.core.normalization import NormalizedMarketOrder
from app.core.security import hash_password
from app.db.session import get_db_session
from app.infra.nats_bus import NullEventBus
from app.main import create_app
from app.repositories.auth_repo import AuthRepository
from app.repositories.catalog_repo import CatalogRepository
from app.repositories.market_repo import MarketRepository
from app.repositories.math_repo import MathRepository
from app.workers.tg.handlers.market import _extract_ench_item_query_and_price
from app.workers.tg_notifier import build_dispatcher
from tests.conftest import FakeEventBus

pytestmark = pytest.mark.integration

REPO_ROOT = Path(__file__).resolve().parents[2]


def _build_client(db_session: AsyncSession) -> httpx.AsyncClient:
    app = create_app(event_bus=NullEventBus(), env="dev")

    async def _override_db() -> AsyncGenerator[AsyncSession, None]:
        yield db_session

    app.dependency_overrides[get_db_session] = _override_db
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
        follow_redirects=False,
    )


async def test_root_redirect_cooking_smart_search_full_aodp_checklist_and_overrides_localization(
    db_session: AsyncSession,
) -> None:
    now = datetime.now(UTC)
    auth_repo = AuthRepository(db_session)
    catalog_repo = CatalogRepository(db_session)
    math_repo = MathRepository(db_session)
    market_repo = MarketRepository(db_session)

    await auth_repo.create_user(
        username="ui_tester",
        display_name="UI Tester",
        password_hash=hash_password("Stage77Pass123!"),
        role="admin",
    )
    await catalog_repo.upsert_items(
        [
            CatalogItemRecord(
                "T7_MEAL_OMELETTE_AVALON", 10, "Avalonian Pork Omelette", "Авалонский омлет", 7, 0, "MEAL"
            ),
            CatalogItemRecord(
                "T7_MEAL_OMELETTE_AVALON@2", 11, "Avalonian Pork Omelette", "Авалонский омлет", 7, 2, "MEAL"
            ),
            CatalogItemRecord("T8_MEAL_STEW@1", 12, "Beef Stew", "Говяжье рагу", 8, 1, "MEAL"),
            CatalogItemRecord("T1_SEAWEED", 13, "Seaweed", "Водоросли", 1, 0, "SEAWEED"),
            CatalogItemRecord("T5_CAPE", 14, "Expert's Cape", "Плащ знатока", 5, 0, "CAPE"),
        ]
    )
    await math_repo.upsert_recipes(
        [
            CraftRecipeSpec(
                item_id="T7_MEAL_OMELETTE_AVALON",
                category="food",
                tier=7,
                enchant=0,
                amount_crafted=10,
                crafting_focus=464,
                item_value=1080,
                ingredients=(IngredientNeed("T8_MILK", 36, returnable=True),),
            ),
            CraftRecipeSpec(
                item_id="T7_MEAL_OMELETTE_AVALON@2",
                category="food",
                tier=7,
                enchant=2,
                amount_crafted=10,
                crafting_focus=1065,
                item_value=1080,
                ingredients=(
                    IngredientNeed("T8_MILK", 36, returnable=True),
                    IngredientNeed("T1_FISHSAUCE_LEVEL2", 90, returnable=True),
                ),
            ),
            CraftRecipeSpec(
                item_id="T8_MEAL_STEW@1",
                category="food",
                tier=8,
                enchant=1,
                amount_crafted=10,
                crafting_focus=800,
                item_value=1200,
                ingredients=(IngredientNeed("T8_MEAT", 72, returnable=True),),
            ),
        ]
    )
    await market_repo.upsert_orders(
        [
            NormalizedMarketOrder(
                order_id=9001,
                item_id="T1_SEAWEED",
                location_id="0007",
                quality=1,
                auction_type="request",
                unit_price=420,
                amount=50,
                expires_at=now + timedelta(days=5),
                source="my_client",
            )
        ],
        now=now,
    )

    async with _build_client(db_session) as client:
        # 1. Root '/' redirects 303 -> /dashboard/capes
        r_root = await client.get("/")
        assert r_root.status_code == 303
        assert r_root.headers["location"] == "/dashboard/capes"

        # Sign in
        r_login = await client.post(
            "/api/v1/auth/login",
            json={"username": "ui_tester", "password": "Stage77Pass123!"},
        )
        assert r_login.status_code == 200
        csrf = client.cookies.get(CSRF_COOKIE_NAME)
        assert csrf is not None

        # 2. Smart search 'омлет 7.2' matches ONLY T7_MEAL_OMELETTE_AVALON@2 and preserves total_recipes=3
        r_cook_72 = await client.get("/api/v1/math/cooking", params={"query": "омлет 7.2"})
        assert r_cook_72.status_code == 200
        d72 = r_cook_72.json()
        assert d72["total_recipes"] == 3
        assert [d["item_id"] for d in d72["dishes"]] == ["T7_MEAL_OMELETTE_AVALON@2"]
        assert d72["seaweed_quote"]["item_id"] == "T1_SEAWEED"
        assert d72["seaweed_quote"]["unit_price"] == 420

        # Missing AODP list contains all 16 missing fish, all 3 sauces, AND dish missing sell price!
        aodp_ids = set(d72["missing_aodp_item_ids"])
        for fish in FISH_FILLET_TABLE:
            assert fish.item_id in aodp_ids
        for sauce in SAUCE_SPECS:
            assert sauce.item_id in aodp_ids
        assert "T7_MEAL_OMELETTE_AVALON@2" in aodp_ids
        assert "T1_SEAWEED" not in aodp_ids  # already has fresh Postgres price

        # Unmatched filter still reports total_recipes == 3 (distinct from empty catalog == 0)
        r_cook_miss = await client.get("/api/v1/math/cooking", params={"query": "несуществующее 8.3"})
        assert r_cook_miss.status_code == 200
        assert r_cook_miss.json()["total_recipes"] == 3
        assert r_cook_miss.json()["dishes"] == []

        # 3. Overrides API returns localized item names and city names instead of raw '0007'
        r_put = await client.put(
            "/api/v1/math/overrides",
            json={"item_id": "T5_CAPE", "location_id": "0007", "unit_price": 13_500},
            headers={"X-CSRF-Token": csrf},
        )
        assert r_put.status_code == 200
        put_body = r_put.json()
        assert put_body["display_name_ru"] == "Плащ знатока"
        assert put_body["location_name"] == "Thetford"

        r_list = await client.get("/api/v1/math/overrides")
        assert r_list.status_code == 200
        listed = r_list.json()
        assert len(listed) == 1
        assert listed[0]["display_name_ru"] == "Плащ знатока"
        assert listed[0]["location_name"] == "Thetford"

        # 4. Templates & dashboard.js Stage 7.7 UX/security parity
        cook_html = (await client.get("/dashboard/cooking")).text
        for elem_id in ("cook-use-focus", "cook-fce", "fillet-reset-btn", "cook-seaweed-bar"):
            assert f'id="{elem_id}"' in cook_html

        ench_html = (await client.get("/dashboard/enchant")).text
        for elem_id in ("ench-my-buys", "ench-aodp-btn"):
            assert f'id="{elem_id}"' in ench_html

        ov_html = (await client.get("/dashboard/overrides")).text
        for elem_id in ("ov-item-search", "ov-search-results"):
            assert f'id="{elem_id}"' in ov_html
        assert "закупки компонентов" in ov_html

        js = (await client.get("/static/dashboard.js")).text
        assert ".innerHTML" not in js
        for token in (
            "navigator.locks",
            "albion-auth-refresh",
            "window.confirm",
            "data.detail",
            "Нет прибыльных ордеров на BM",
            "path_a_cost",
            "path_b_cost",
            "current_best_buy",
            "q_low_profitable_qty",
        ):
            assert token in js


async def test_telegram_ench_space_silver_filtering_and_food_dynamic_batch(
    db_session: AsyncSession,
    fake_event_bus: FakeEventBus,
) -> None:
    # Pure tail-price extractor unit checks
    assert _extract_ench_item_query_and_price(["демоническая", "броня", "6", "135", "000"]) == (
        "демоническая броня 6",
        135_000,
    )
    assert _extract_ench_item_query_and_price(["демоническая", "броня", "6"]) == ("демоническая броня 6", None)
    assert _extract_ench_item_query_and_price(["броня", "1", "250", "000"]) == ("броня", 1_250_000)
    assert _extract_ench_item_query_and_price(["броня", "T8", "6", "135", "000"]) == ("броня T8", 6_135_000)
    assert _extract_ench_item_query_and_price(["броня", "6", "50", "000"]) == ("броня 6", 50_000)
    assert _extract_ench_item_query_and_price(["броня", "6", "000"]) == ("броня", 6_000)
    assert _extract_ench_item_query_and_price(["сапоги", "5", "750"]) == ("сапоги 5", 750)
    assert _extract_ench_item_query_and_price(["броня", "6", "000", "000"]) == ("броня", 6_000_000)
    assert _extract_ench_item_query_and_price(["броня", "T6", "6", "500"]) == ("броня T6", 6_500)
    assert _extract_ench_item_query_and_price(["броня", "6", "5", "000"]) == ("броня 6", 5_000)

    now = datetime.now(UTC)
    catalog_repo = CatalogRepository(db_session)
    market_repo = MarketRepository(db_session)
    math_repo = MathRepository(db_session)

    await catalog_repo.upsert_items(
        [
            CatalogItemRecord("T2_CAPE", 1, "Novice's Cape", "Плащ новичка", 2, 0, "CAPE"),
            CatalogItemRecord(
                "T6_ARTEFACT_ARMOR_PLATE_HELL", 2, "Demonic Plates", "Демоническая пластина", 6, 0, "ART"
            ),
            CatalogItemRecord("T6_TOOL_PICK", 3, "Master's Pickaxe", "Кирка мастера", 6, 0, "TOOL"),
            CatalogItemRecord("T6_ARMOR_PLATE_HELL", 4, "Master's Demon Armor", "Демоническая броня", 6, 0, "ARMOR"),
            CatalogItemRecord("T6_ARMOR_PLATE_HELL@1", 5, "Master's Demon Armor", "Демоническая броня", 6, 1, "ARMOR"),
            CatalogItemRecord("T5_MEAL_ROAST_FISH", 6, "Roasted Fish", "Жареная рыба", 5, 0, "MEAL"),
        ]
    )
    await math_repo.upsert_recipes(
        [
            CraftRecipeSpec(
                item_id="T5_MEAL_ROAST_FISH",
                category="food",
                tier=5,
                enchant=0,
                amount_crafted=1,
                crafting_focus=120,
                item_value=300,
                ingredients=(IngredientNeed("T1_FISHCHOPS", 5, returnable=True),),
            )
        ]
    )
    seed = [
        (801, "T6_RUNE", "0007", "request", 100),
        (802, "T6_SOUL", "0007", "request", 250),
        (803, "T6_RELIC", "0007", "request", 1000),
        (804, "T6_ARMOR_PLATE_HELL", "0007", "offer", 100_000),
        (805, "T6_ARMOR_PLATE_HELL@1", "0007", "offer", 150_000),
        (806, "T6_ARMOR_PLATE_HELL@2", "0007", "offer", 220_000),
        (807, "T1_FISHCHOPS", "0007", "request", 200),
        (808, "T5_MEAL_ROAST_FISH", "3005", "offer", 2500),
    ]
    await market_repo.upsert_orders(
        [
            NormalizedMarketOrder(
                order_id=oid,
                item_id=iid,
                location_id=loc,
                quality=1,
                auction_type=side,
                unit_price=price,
                amount=10,
                expires_at=now + timedelta(days=5),
                source="my_client",
            )
            for oid, iid, loc, side, price in seed
        ],
        now=now,
    )

    @asynccontextmanager
    async def session_factory() -> Any:
        yield db_session

    dp = build_dispatcher(
        session_factory=session_factory,  # type: ignore[arg-type]
        event_bus=fake_event_bus,
        allowed_chat_ids=[999001],
    )
    bot = Bot(token="123456:ABCDEF_fake_token_for_tests_only")
    replies: list[str] = []

    async def fake_make_request(_bot: Bot, method: Any, **_kwargs: Any) -> Any:
        text = getattr(method, "text", None)
        if isinstance(text, str):
            replies.append(text)
        return Message(
            message_id=len(replies) + 10,
            date=now,
            chat=Chat(id=999001, type="private"),
            text=text or "",
        )

    bot.session.make_request = AsyncMock(side_effect=fake_make_request)  # type: ignore[method-assign]

    def _mk(uid: int, text: str) -> Update:
        return Update(
            update_id=uid,
            message=Message(
                message_id=uid,
                date=now,
                chat=Chat(id=999001, type="private"),
                from_user=TgUser(id=999001, is_bot=False, first_name="Daniil"),
                text=text,
            ),
        )

    try:
        # 1. /ench slot mode with space-grouped silver '135 000' -> shows .0->.2 and valid total
        await dp.feed_update(bot, _mk(1, "/ench 192 6 135 000"))
        assert ".0→.2" in replies[-1]
        assert "154 680" in replies[-1] or "итого" in replies[-1]

        # 2. /ench item mode with bare tier '6' + space-grouped price '100 000' -> skips artefact, shows выгода & профит
        await dp.feed_update(bot, _mk(2, "/ench демоническая броня 6 100 000"))
        assert "Демоническая броня" in replies[-1]
        assert "Слот: <b>192</b> арт." in replies[-1]
        assert "выгода" in replies[-1] and "профит" in replies[-1]

        # 3. /ench on non-enchantable tool or T2 cape returns clear rejection
        await dp.feed_update(bot, _mk(3, "/ench кирка"))
        assert "не зачаровываются" in replies[-1].lower()
        await dp.feed_update(bot, _mk(4, "/ench плащ новичка"))
        assert "не зачаровываются" in replies[-1].lower()

        # 4. /food displays dynamic batch (×1) and distinguishes unmatched query vs empty DB
        await dp.feed_update(bot, _mk(5, "/food рыба"))
        assert "(×1)" in replies[-1]
        assert "батч 10 шт." not in replies[-1]

        await dp.feed_update(bot, _mk(6, "/food несуществующееблюдо"))
        assert "По запросу ничего не найдено" in replies[-1]
        assert "sync_catalog" not in replies[-1]
    finally:
        await bot.session.close()


def test_readme_documents_day0_stage7_setup() -> None:
    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    for required in (
        "JWT_SECRET_KEY",
        "TRUSTED_PROXY_IPS",
        "scripts.sync_catalog",
        "scripts.manage_users",
        "--password-stdin",
        "/login",
        "/dashboard/capes",
        "/food",
        "/ench",
        "896m",
        "swap",
    ):
        assert required in readme, f"README.md missing Day-0 section/token: {required}"
