"""Stage 7.4 integration regressions: Web UI pages, XSS/CSP/redirect safety, Caddyfile, and TG /food + /ench."""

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

from app.core.catalog_parser import CatalogItemRecord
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
from app.workers.tg_notifier import build_dispatcher
from tests.conftest import FakeEventBus

pytestmark = pytest.mark.integration

REPO_ROOT = Path(__file__).resolve().parents[2]


def _build_web_client(db_session: AsyncSession) -> httpx.AsyncClient:
    app = create_app(event_bus=NullEventBus(), env="dev")

    async def _override_db() -> AsyncGenerator[AsyncSession, None]:
        yield db_session

    app.dependency_overrides[get_db_session] = _override_db
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
        follow_redirects=False,
    )


async def test_dashboard_auth_redirects_xss_escaping_csp_and_static_assets(db_session: AsyncSession) -> None:
    repo = AuthRepository(db_session)
    await repo.create_user(
        username="xss_tester",
        display_name='<script>alert("xss")</script>',
        password_hash=hash_password("WebUiPass123!"),
        role="admin",
    )
    await db_session.flush()

    async with _build_web_client(db_session) as client:
        # 1. Unauthenticated /dashboard/* redirects to /login?next=...
        for path in ("/dashboard/capes", "/dashboard/cooking", "/dashboard/enchant", "/dashboard/overrides"):
            r = await client.get(path)
            assert r.status_code == 303
            assert r.headers["location"].startswith("/login?next=")

        # 2. Open redirect defense on /login?next=//evil.com and /login?next=/dashboardevil
        for bad_next in ("//evil.example/steal", "/dashboardevil"):
            r_login_page = await client.get("/login", params={"next": bad_next})
            assert r_login_page.status_code == 200
            assert 'data-next="/dashboard/capes"' in r_login_page.text
            assert bad_next not in r_login_page.text
        assert "script-src 'self'" in r_login_page.headers.get("content-security-policy", "")
        assert "unsafe-inline" not in r_login_page.headers.get("content-security-policy", "")

        # 3. Sign in and verify all 4 dashboard pages render cleanly with HTML-escaped display_name
        r_auth = await client.post(
            "/api/v1/auth/login",
            json={"username": "xss_tester", "password": "WebUiPass123!"},
        )
        assert r_auth.status_code == 200

        for path in ("/dashboard/capes", "/dashboard/cooking", "/dashboard/enchant", "/dashboard/overrides"):
            page = await client.get(path)
            assert page.status_code == 200
            assert page.headers.get("cache-control") == "no-store"
            assert page.headers.get("x-frame-options") == "DENY"
            assert "<script>alert(" not in page.text
            assert "&lt;script&gt;alert(&#34;xss&#34;)&lt;/script&gt;" in page.text

        # 4. Static assets served & dashboard.js contains zero raw innerHTML assignments
        r_css = await client.get("/static/dashboard.css")
        r_js = await client.get("/static/dashboard.js")
        assert r_css.status_code == 200
        assert r_js.status_code == 200
        assert ".innerHTML" not in r_js.text


def test_caddyfile_exposes_only_approved_routes() -> None:
    content = (REPO_ROOT / "Caddyfile").read_text(encoding="utf-8")
    for expected in (
        "path /health",
        "path /*/marketorders.ingest",
        "path /*/myorders.ingest",
        "path /login",
        "path /dashboard",
        "path /dashboard/*",
        "path /static/*",
        "path /api/v1/auth/*",
        "path /api/v1/math/*",
        "respond 404",
    ):
        assert expected in content
    for forbidden in ("/docs", "/openapi.json", "/api/v1/market", "/api/v1/tracked-orders"):
        assert forbidden not in content


async def test_telegram_food_and_ench_commands_only(
    db_session: AsyncSession,
    fake_event_bus: FakeEventBus,
) -> None:
    now = datetime.now(UTC)
    market_repo = MarketRepository(db_session)
    math_repo = MathRepository(db_session)
    catalog_repo = CatalogRepository(db_session)

    await catalog_repo.upsert_items(
        [
            CatalogItemRecord(
                "T7_MEAL_OMELETTE_AVALON@2", 200, "Avalonian Pork Omelette", "Авалонский омлет", 7, 2, "MEAL"
            ),
            CatalogItemRecord("T6_ARMOR_PLATE_HELL", 201, "Master's Demon Armor", "Демоническая броня", 6, 0, "ARMOR"),
        ]
    )
    await math_repo.upsert_recipes(
        [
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
                    IngredientNeed("T7_MEAT", 72, returnable=True),
                    IngredientNeed("T5_EGG", 18, returnable=True),
                    IngredientNeed("T1_FISHSAUCE_LEVEL2", 90, returnable=True),
                    IngredientNeed("QUESTITEM_TOKEN_AVALON", 90, returnable=False),
                ),
            )
        ]
    )
    seed_orders = [
        (501, "T1_FISHCHOPS", "0007", "request", 210),
        (502, "T1_SEAWEED", "0007", "request", 400),
        (503, "T8_MILK", "0007", "request", 400),
        (504, "T7_MEAT", "0007", "request", 500),
        (505, "T5_EGG", "0007", "request", 300),
        (506, "QUESTITEM_TOKEN_AVALON", "0007", "request", 3000),
        (507, "T7_MEAL_OMELETTE_AVALON@2", "3005", "offer", 130_000),
        (508, "T6_RUNE", "0007", "request", 100),
        (509, "T6_SOUL", "0007", "request", 250),
        (510, "T6_RELIC", "0007", "request", 1000),
        (511, "T6_ARMOR_PLATE_HELL", "0007", "offer", 100_000),
        (512, "T6_ARMOR_PLATE_HELL@1", "0007", "offer", 145_000),
    ]
    await market_repo.upsert_orders(
        [
            NormalizedMarketOrder(
                order_id=oid,
                item_id=item_id,
                location_id=loc,
                quality=1,
                auction_type=side,
                unit_price=price,
                amount=10,
                expires_at=now + timedelta(days=7),
                source="my_client",
            )
            for oid, item_id, loc, side, price in seed_orders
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
        await dp.feed_update(bot, _mk(1, "/food"))
        assert len(replies) == 1
        assert "Соус .1" in replies[-1]
        assert "Авалонский омлет" in replies[-1]
        assert "/фок" in replies[-1]

        await dp.feed_update(bot, _mk(2, "/ench 192 6 100000"))
        assert len(replies) == 2
        assert "Слот: <b>192</b> арт." in replies[-1]
        assert ".0→.1" in replies[-1]

        await dp.feed_update(bot, _mk(3, "/ench демоническая броня"))
        assert len(replies) == 3
        assert "Демоническая броня" in replies[-1]
        assert "Слот: <b>192</b> арт." in replies[-1]

        await dp.feed_update(bot, _mk(4, "/ench"))
        assert len(replies) == 4
        assert "Использование:" in replies[-1]

        await dp.feed_update(bot, _mk(5, "/ench 192 T9"))
        assert len(replies) == 5
        assert "T4–T8" in replies[-1]
    finally:
        await bot.session.close()
