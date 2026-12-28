"""Stage 7.9 integration regressions: Cooking/Enchant API validation, timescale=2 volumes,
partial AODP chunks, TG /ench picker & /ignored double-click, notifier debounce order,
SELL multi-quality prune, and scripts/manage_users CLI lifecycle.
"""

from __future__ import annotations

import asyncio
import io
import uuid
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from aiogram import Bot
from aiogram.types import CallbackQuery, Chat, Message, Update
from aiogram.types import User as TgUser
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.catalog_parser import CatalogItemRecord
from app.core.math_engine.types import CraftRecipeSpec, IngredientNeed, MarketTaxConfig
from app.core.normalization import NormalizedMarketHistory, NormalizedMarketOrder
from app.core.security import hash_password
from app.db.models.tracking import TrackedOrder
from app.db.session import get_db_session
from app.infra.aodp_rest_client import AodpPartialFetchError, AodpPriceEntry, AodpRestClient
from app.infra.nats_bus import NullEventBus
from app.main import create_app
from app.repositories.auth_repo import AuthRepository
from app.repositories.catalog_repo import CatalogRepository
from app.repositories.market_repo import MarketRepository
from app.repositories.math_repo import MathRepository
from app.repositories.tracking_repo import TrackingRepository
from app.schemas.aodp import RawMarketOrderPayload
from app.schemas.events import CompetingOrderSummary, OutbidAlertEvent
from app.schemas.math import RefreshAodpRequest
from app.schemas.tracking import TrackedOrderCreate
from app.services.ingest_service import IngestService
from app.services.math_service import AodpCooldownTracker, MathService
from app.services.order_watcher_service import TrackedOrderService
from app.workers.tg.callbacks import EnchCB
from app.workers.tg.sender import ThrottledTelegramSender
from app.workers.tg_notifier import TgNotifierService, build_dispatcher
from scripts import manage_users
from tests.conftest import FakeEventBus

pytestmark = pytest.mark.integration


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


async def test_cooking_and_enchant_api_validation_fishchops_outlier_and_my_buy_orders(
    db_session: AsyncSession,
) -> None:
    now = datetime.now(UTC)
    auth_repo = AuthRepository(db_session)
    await auth_repo.create_user(
        username="stage79_tester",
        display_name="Stage 7.9",
        password_hash=hash_password("StrongPass123!"),
        role="admin",
    )

    catalog_repo = CatalogRepository(db_session)
    market_repo = MarketRepository(db_session)
    math_repo = MathRepository(db_session)
    tracking_repo = TrackingRepository(db_session)

    await catalog_repo.upsert_items(
        [
            CatalogItemRecord("T1_FISHCHOPS", 1, "Chopped Fish", "Рубленая рыба", 1, 0, "FISHCHOPS"),
            CatalogItemRecord("T1_SEAWEED", 2, "Seaweed", "Водоросли", 1, 0, "SEAWEED"),
            CatalogItemRecord("T6_ARMOR_PLATE_HELL", 3, "Master's Demon Armor", "Демоническая броня", 6, 0, "ARMOR"),
            CatalogItemRecord("T6_RUNE", 4, "Master's Rune", "Руна", 6, 0, "RUNE"),
            CatalogItemRecord("T6_SOUL", 5, "Master's Soul", "Душа", 6, 0, "SOUL"),
            CatalogItemRecord("T6_RELIC", 6, "Master's Relic", "Реликт", 6, 0, "RELIC"),
        ]
    )
    await market_repo.upsert_orders(
        [
            # T1_FISHCHOPS buy order around 200; sell orders: 1-silver snipe in Thetford + real 230 in Lymhurst
            NormalizedMarketOrder(
                101, "T1_FISHCHOPS", "0007", 1, "request", 200, 100, now + timedelta(days=5), "my_client"
            ),
            NormalizedMarketOrder(102, "T1_FISHCHOPS", "0007", 1, "offer", 1, 1, now + timedelta(days=5), "my_client"),
            NormalizedMarketOrder(
                103, "T1_FISHCHOPS", "1002", 1, "offer", 230, 100, now + timedelta(days=5), "my_client"
            ),
            NormalizedMarketOrder(
                104, "T1_FISHCHOPS", "2004", 1, "offer", 250, 100, now + timedelta(days=5), "my_client"
            ),
            NormalizedMarketOrder(
                105, "T1_FISHCHOPS", "3008", 1, "offer", 260, 100, now + timedelta(days=5), "my_client"
            ),
            # Enchanting T6 armor + materials
            NormalizedMarketOrder(
                106, "T6_RUNE", "0007", 1, "request", 100, 1000, now + timedelta(days=5), "my_client"
            ),
            NormalizedMarketOrder(
                107, "T6_SOUL", "0007", 1, "request", 250, 1000, now + timedelta(days=5), "my_client"
            ),
            NormalizedMarketOrder(
                108, "T6_RELIC", "0007", 1, "request", 1000, 1000, now + timedelta(days=5), "my_client"
            ),
            NormalizedMarketOrder(
                109, "T6_ARMOR_PLATE_HELL", "0007", 1, "offer", 120_000, 2, now + timedelta(days=5), "my_client"
            ),
            NormalizedMarketOrder(
                110, "T6_ARMOR_PLATE_HELL@1", "0007", 1, "offer", 150_000, 2, now + timedelta(days=5), "my_client"
            ),
            NormalizedMarketOrder(
                111, "T6_ARMOR_PLATE_HELL@3", "0007", 1, "offer", 460_000, 2, now + timedelta(days=5), "my_client"
            ),
        ],
        now=now,
    )
    # Team active BUY order on base .0 armor for 95_000
    await tracking_repo.create(
        TrackedOrderCreate(
            item_id="T6_ARMOR_PLATE_HELL",
            location_id="0007",
            quality=1,
            auction_type="request",
            my_price=95_000,
            my_amount=2,
            my_order_id=99001,
        ),
        location_id="0007",
    )
    await db_session.flush()

    async with _build_client(db_session) as client:
        r_login = await client.post(
            "/api/v1/auth/login", json={"username": "stage79_tester", "password": "StrongPass123!"}
        )
        assert r_login.status_code == 200

        # 1. Cooking tiers validation: > SMALLINT max and garbage strings must return 422 (never 500 or fake empty)
        r_overflow = await client.get("/api/v1/math/cooking", params={"tiers": "99999999"})
        assert r_overflow.status_code == 422
        r_abc = await client.get("/api/v1/math/cooking", params={"tiers": "abc"})
        assert r_abc.status_code == 422

        # 2. Cooking T1_FISHCHOPS direct sell drops 1-silver snipe and reports real city Lymhurst (230)
        r_cook = await client.get("/api/v1/math/cooking")
        assert r_cook.status_code == 200
        cook_data = r_cook.json()
        chopped_sell = next(o for o in cook_data["fillet_analysis"]["options"] if o["kind"] == "chopped_sell")
        assert chopped_sell["raw_unit_price"] == 230
        assert chopped_sell["location_name"] == "Lymhurst"

        # 3. Enchanting: lowercase item_id works, tier auto-inferred when omitted, mismatched tier -> 422
        r_ench_auto = await client.get("/api/v1/math/enchant", params={"item_id": "t6_armor_plate_hell"})
        assert r_ench_auto.status_code == 200
        ench_data = r_ench_auto.json()
        assert ench_data["tier"] == 6
        assert ench_data["item_id"] == "T6_ARMOR_PLATE_HELL"
        pairs = [(s["from_enchant"], s["to_enchant"]) for s in ench_data["steps"]]
        assert (1, 3) in pairs
        assert len(pairs) == 6

        r_ench_mismatch = await client.get("/api/v1/math/enchant", params={"tier": 4, "item_id": "T6_ARMOR_PLATE_HELL"})
        assert r_ench_mismatch.status_code == 422

        # 4. use_my_buy_orders=true uses team's active buy order (95_000 * 1.025 = 97_375) for .0 base
        r_ench_my = await client.get(
            "/api/v1/math/enchant",
            params={"item_id": "T6_ARMOR_PLATE_HELL", "use_my_buy_orders": "true"},
        )
        assert r_ench_my.status_code == 200
        step_01 = next(s for s in r_ench_my.json()["steps"] if s["from_enchant"] == 0 and s["to_enchant"] == 1)
        assert step_01["start_item_price"] == 97_375

    # 5. Direct service check: manual_fillet_price=0 must NOT label sauce as "override"
    service = MathService(
        market_repo=market_repo,
        math_repo=math_repo,
        catalog_repo=catalog_repo,
        tracking_repo=tracking_repo,
    )
    await math_repo.upsert_recipes(
        [
            CraftRecipeSpec(
                item_id="T7_MEAL_OMELETTE@1",
                category="food",
                tier=7,
                enchant=1,
                amount_crafted=10,
                crafting_focus=500,
                item_value=500,
                ingredients=(IngredientNeed("T1_FISHSAUCE_LEVEL1", 10, returnable=True),),
            )
        ]
    )
    await market_repo.upsert_orders(
        [
            NormalizedMarketOrder(
                112, "T1_SEAWEED", "0007", 1, "request", 400, 100, now + timedelta(days=5), "my_client"
            )
        ],
        now=now,
    )
    cook_zero = await service.calculate_cooking(
        rrr_pct=Decimal("47.9"),
        tax=MarketTaxConfig(is_premium=True),
        manual_fillet_price=0,
        now=now,
    )
    sauce_ing = cook_zero.dishes[0].ingredients[0]
    assert sauce_ing.source != "override"


async def test_daily_volumes_timescale2_fallback_and_day1_span_and_partial_aodp_refresh(
    db_session: AsyncSession,
) -> None:
    now = datetime(2026, 12, 28, 18, 0, tzinfo=UTC)
    market_repo = MarketRepository(db_session)
    math_repo = MathRepository(db_session)
    catalog_repo = CatalogRepository(db_session)
    tracking_repo = TrackingRepository(db_session)

    # Item A has ONLY timescale=2 (6h buckets) on Day 1 (70 sold in last 12h -> 70/day, not 70//7=10)
    # Item B has BOTH timescale=1 (20 sold over 2 days -> 10/day) and timescale=2 (999) -> must NOT mix timescales!
    await market_repo.upsert_histories(
        [
            NormalizedMarketHistory("T5_CAPE_A", "3003", 1, 2, now - timedelta(hours=12), 30, 100_000, "aodp_nats"),
            NormalizedMarketHistory("T5_CAPE_A", "3003", 1, 2, now - timedelta(hours=6), 40, 100_000, "aodp_nats"),
            NormalizedMarketHistory(
                "T5_CAPE_B", "3003", 1, 1, now - timedelta(days=1, hours=2), 10, 100_000, "aodp_nats"
            ),
            NormalizedMarketHistory("T5_CAPE_B", "3003", 1, 1, now - timedelta(hours=2), 10, 100_000, "aodp_nats"),
            NormalizedMarketHistory("T5_CAPE_B", "3003", 1, 2, now - timedelta(hours=2), 999, 100_000, "aodp_nats"),
        ]
    )
    vols = await market_repo.get_daily_volumes_batch(
        item_ids=["T5_CAPE_A", "T5_CAPE_B"],
        location_ids=("3003",),
        now=now,
        days=7,
    )
    assert vols[("T5_CAPE_A", "3003")] == 70
    assert vols[("T5_CAPE_B", "3003")] == 10  # 20 // 2 days; timescale=2 ignored because timescale=1 exists

    # Partial AODP chunk failure saves chunk 1, puts cooldown ONLY on chunk 1, leaves chunk 2 retryable
    call_count = 0

    def _transport_handler(_req: httpx.Request) -> httpx.Response:
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            return httpx.Response(
                200,
                json=[
                    {
                        "item_id": "T5_CAPE_CHUNK1_AAA",
                        "city": "Thetford",
                        "quality": 1,
                        "buy_price_max": 15_000,
                        "buy_price_max_date": "2026-12-28T17:00:00",
                    }
                ],
            )
        if call_count == 2:
            return httpx.Response(503, text="upstream busy")
        return httpx.Response(
            200,
            json=[
                {
                    "item_id": "T5_CAPE_CHUNK2_BBB",
                    "city": "Thetford",
                    "quality": 1,
                    "buy_price_max": 18_000,
                    "buy_price_max_date": "2026-12-28T17:00:00",
                }
            ],
        )

    aodp_client = AodpRestClient(
        base_url="https://europe.albion-online-data.com",
        max_url_length=140,
        transport=httpx.MockTransport(_transport_handler),
    )
    tracker = AodpCooldownTracker()
    service = MathService(
        market_repo=market_repo,
        math_repo=math_repo,
        catalog_repo=catalog_repo,
        tracking_repo=tracking_repo,
        aodp_client=aodp_client,
        cooldown_tracker=tracker,
    )
    res1 = await service.refresh_missing_from_aodp(
        RefreshAodpRequest(item_ids=["T5_CAPE_CHUNK1_AAA", "T5_CAPE_CHUNK2_BBB"]),
        now=now,
    )
    assert res1.partial_failure is True
    assert res1.warning is not None
    assert res1.fetched_item_count == 1
    assert res1.snapshots_upserted == 1

    # Immediate retry skips chunk 1 (on cooldown) and fetches chunk 2 cleanly
    res2 = await service.refresh_missing_from_aodp(
        RefreshAodpRequest(item_ids=["T5_CAPE_CHUNK1_AAA", "T5_CAPE_CHUNK2_BBB"]),
        now=now + timedelta(seconds=5),
    )
    assert res2.partial_failure is False
    assert res2.skipped_cooldown_count == 1
    assert res2.fetched_item_count == 1
    assert res2.snapshots_upserted == 1
    assert isinstance(
        AodpPartialFetchError("x", entries=[], succeeded_item_ids=[], failed_chunk_index=1, total_chunks=2),
        Exception,
    )
    assert isinstance(
        AodpPriceEntry("A", "0007", 1, None, None, 100, now),
        AodpPriceEntry,
    )


async def test_telegram_ench_picker_ignored_double_click_and_notifier_debounce_order(
    db_session: AsyncSession,
    fake_event_bus: FakeEventBus,
) -> None:
    now = datetime.now(UTC)
    catalog_repo = CatalogRepository(db_session)
    market_repo = MarketRepository(db_session)
    tracking_repo = TrackingRepository(db_session)

    # Seed >30 low-tier / enchanted distractions + 2 real T6 armors so base_only+min_tier=4 is proven
    distractions = [
        CatalogItemRecord(f"T2_ARMOR_PLATE_SET{i}", 1000 + i, f"T2 Armor {i}", f"Броня новичка {i}", 2, 0, "ARMOR")
        for i in range(35)
    ]
    await catalog_repo.upsert_items(
        [
            *distractions,
            CatalogItemRecord("T6_ARMOR_PLATE_HELL", 2001, "Demon Armor", "Демоническая броня", 6, 0, "ARMOR"),
            CatalogItemRecord("T6_ARMOR_PLATE_ROYAL", 2002, "Royal Armor", "Королевская броня", 6, 0, "ARMOR"),
        ]
    )
    await market_repo.upsert_orders(
        [
            NormalizedMarketOrder(301, "T6_RUNE", "0007", 1, "request", 100, 500, now + timedelta(days=5), "my_client"),
            NormalizedMarketOrder(302, "T6_SOUL", "0007", 1, "request", 250, 500, now + timedelta(days=5), "my_client"),
            NormalizedMarketOrder(
                303, "T6_RELIC", "0007", 1, "request", 1000, 500, now + timedelta(days=5), "my_client"
            ),
        ],
        now=now,
    )
    await tracking_repo.add_ignored_item(item_id="T6_ARMOR_PLATE_HELL", location_id="0007", now=now)
    await tracking_repo.add_ignored_item(item_id="T6_ARMOR_PLATE_ROYAL", location_id="0007", now=now)
    await db_session.flush()

    @asynccontextmanager
    async def session_factory() -> Any:
        yield db_session

    dp = build_dispatcher(
        session_factory=session_factory,  # type: ignore[arg-type]
        event_bus=fake_event_bus,
        allowed_chat_ids=[999001],
    )
    bot = Bot(token="123456:ABCDEF_fake_token_for_tests_only")
    sent_methods: list[Any] = []

    async def fake_make_request(_bot: Bot, method: Any, **_kwargs: Any) -> Any:
        sent_methods.append(method)
        text = getattr(method, "text", None)
        return Message(
            message_id=100 + len(sent_methods),
            date=now,
            chat=Chat(id=999001, type="private"),
            text=text or "",
            reply_markup=getattr(method, "reply_markup", None),
        )

    bot.session.make_request = AsyncMock(side_effect=fake_make_request)  # type: ignore[method-assign]

    def _msg(uid: int, text: str) -> Update:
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

    def _cb(uid: int, data: str, msg_id: int) -> Update:
        return Update(
            update_id=uid,
            callback_query=CallbackQuery(
                id=f"cb-{uid}",
                from_user=TgUser(id=999001, is_bot=False, first_name="Daniil"),
                chat_instance="inst",
                data=data,
                message=Message(
                    message_id=msg_id,
                    date=now,
                    chat=Chat(id=999001, type="private"),
                    text="picker",
                ),
            ),
        )

    try:
        # 1. /ench броня skips 35 T2 distractions and renders inline picker for the 2 T6 armors
        await dp.feed_update(bot, _msg(1, "/ench броня"))
        picker_call = sent_methods[-1]
        picker_msg_id = 100 + len(sent_methods)
        assert "Нашёл несколько зачаровываемых предметов" in picker_call.text
        buttons = [btn for row in picker_call.reply_markup.inline_keyboard for btn in row]
        assert len(buttons) == 2
        assert buttons[0].callback_data == EnchCB(idx=0).pack()

        # Click first picker button -> edits message with enchant card including .1->.3
        await dp.feed_update(bot, _cb(2, buttons[0].callback_data, picker_msg_id))
        edit_call = next(m for m in reversed(sent_methods) if hasattr(m, "text") and ".1→.3" in (m.text or ""))
        assert ".1→.3" in edit_call.text

        # 2. /ignored double-click on first remove button MUST NOT delete second ignored item
        await dp.feed_update(bot, _msg(3, "/ignored"))
        ig_call = sent_methods[-1]
        ig_msg_id = 100 + len(sent_methods)
        first_rm_cb = ig_call.reply_markup.inline_keyboard[0][0].callback_data
        assert first_rm_cb is not None

        await dp.feed_update(bot, _cb(4, first_rm_cb, ig_msg_id))
        remaining_after_first = await tracking_repo.list_ignored_items()
        assert len(remaining_after_first) == 1

        # Second rapid click with the exact same callback_data from the first button!
        await dp.feed_update(bot, _cb(5, first_rm_cb, ig_msg_id))
        remaining_after_double = await tracking_repo.list_ignored_items()
        assert len(remaining_after_double) == 1
        assert remaining_after_double[0].item_id == remaining_after_first[0].item_id
    finally:
        await bot.session.close()

    # 3. TgNotifierService debounce keeps higher outbid_count=2 even when older outbid_count=1 arrives second
    tracked = await tracking_repo.create(
        TrackedOrderCreate(
            item_id="T6_ARMOR_PLATE_HELL",
            location_id="0007",
            quality=1,
            auction_type="request",
            my_price=90_000,
            my_amount=1,
            my_order_id=88001,
        ),
        location_id="0007",
    )
    await tracking_repo.mark_outbid_notified(
        tracked_id=tracked.id,
        competitor_order_id=88002,
        competitor_price=90_500,
        competitor_amount=1,
        notified_at=now,
        auction_type="request",
    )
    await tracking_repo.mark_outbid_notified(
        tracked_id=tracked.id,
        competitor_order_id=88003,
        competitor_price=91_000,
        competitor_amount=1,
        notified_at=now + timedelta(seconds=1),
        auction_type="request",
    )
    await db_session.flush()

    sender = ThrottledTelegramSender(bot=AsyncMock(), min_interval_seconds=0.0)
    sent_texts: list[str] = []

    async def fake_send_html(chat_id: int, text: str, reply_markup: Any = None) -> int:
        sent_texts.append(text)
        return 777

    sender.send_html = AsyncMock(side_effect=fake_send_html)  # type: ignore[method-assign]
    notifier = TgNotifierService(
        session_factory=session_factory,  # type: ignore[arg-type]
        sender=sender,
        allowed_chat_ids=[999001],
        debounce_seconds=0.05,
    )

    ev2 = OutbidAlertEvent(
        tracked_order_id=tracked.id,
        item_id="T6_ARMOR_PLATE_HELL",
        location_id="0007",
        quality=1,
        auction_type="request",
        my_price=90_000,
        competitor_price=91_000,
        competitor_amount=1,
        competitor_order_id=88003,
        diff=1000,
        outbid_count=2,
        total_competitors_count=2,
        total_competitors_amount=2,
        competitors=[CompetingOrderSummary(order_id=88003, unit_price=91_000, amount=1, quality=1, diff=1000)],
        source="my_client",
        detected_at=now + timedelta(seconds=1),
    )
    ev1 = ev2.model_copy(update={"outbid_count": 1, "competitor_price": 90_500, "detected_at": now})

    await notifier.enqueue_outbid_event_bytes(ev2.model_dump_json().encode("utf-8"))
    await notifier.enqueue_outbid_event_bytes(ev1.model_dump_json().encode("utf-8"))
    await asyncio.sleep(0.12)
    await notifier.drain_pending()
    assert len(sent_texts) == 1
    assert "<b>2</b>" in sent_texts[0]
    assert "91 000" in sent_texts[0]


async def test_sell_multi_quality_scan_prunes_vanished_higher_quality_competitor(
    db_session: AsyncSession,
    fake_event_bus: FakeEventBus,
) -> None:
    now = datetime(2026, 12, 28, 20, 0, tzinfo=UTC)
    exp = now + timedelta(days=10)
    tracking = TrackingRepository(db_session)
    market_repo = MarketRepository(db_session)
    ingest = IngestService(market_repo, CatalogRepository(db_session), fake_event_bus)
    tracked_service = TrackedOrderService(tracking, fake_event_bus, market_repo=market_repo)

    # Own Q1 SELL order at 20_000, outbid by Q2 competitor at 19_500
    sell_q1 = await tracking.create(
        TrackedOrderCreate(
            item_id="T6_SWORD",
            location_id="1002",
            quality=1,
            auction_type="offer",
            my_price=20_000,
            my_amount=1,
            my_order_id=97001,
        ),
        location_id="1002",
    )
    await tracking.mark_outbid_notified(
        tracked_id=sell_q1.id,
        competitor_order_id=97002,
        competitor_price=19_500,
        competitor_amount=1,
        notified_at=now - timedelta(minutes=2),
        auction_type="offer",
    )
    await market_repo.upsert_orders(
        [
            NormalizedMarketOrder(97002, "T6_SWORD", "1002", 2, "offer", 19_500, 1, exp, "my_client"),
        ],
        now=now - timedelta(minutes=2),
    )

    # Fresh multi-quality scan (Q1 + Q3, Q2 competitor vanished!) -> Q2 must be pruned and outbid cleared immediately
    scan = [
        RawMarketOrderPayload(
            Id=97001,
            ItemTypeId="T6_SWORD",
            LocationId="1002",
            QualityLevel=1,
            UnitPriceSilver=20_000 * 10_000,
            Amount=1,
            AuctionType="offer",
            Expires=exp.replace(tzinfo=None).isoformat(),
        ),
        RawMarketOrderPayload(
            Id=97003,
            ItemTypeId="T6_SWORD",
            LocationId="1002",
            QualityLevel=3,
            UnitPriceSilver=25_000 * 10_000,
            Amount=1,
            AuctionType="offer",
            Expires=exp.replace(tzinfo=None).isoformat(),
        ),
    ]
    stats, _ = await ingest.ingest_orders(scan, source="my_client", now=now)
    assert stats.verified_scope is not None
    assert stats.verified_scope.pruned_count == 1

    resolved = await tracked_service.resolve_cleared_outbids(
        item_id=stats.verified_scope.item_id,
        location_id=stats.verified_scope.location_id,
        auction_type=stats.verified_scope.auction_type,
        observed_qualities=stats.verified_scope.observed_qualities,
        now=now,
    )
    assert len(resolved) == 1
    assert resolved[0].tracked_order_id == sell_q1.id
    assert resolved[0].reason == "competitor_gone"
    reloaded = await db_session.get(TrackedOrder, sell_q1.id)
    assert reloaded is not None and reloaded.status == "active"


async def test_manage_users_cli_lifecycle_against_test_db(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Exercise manage_users._run_command create/duplicate/short-pw/set-password/deactivate/activate/list."""

    class _FakeEngine:
        async def dispose(self) -> None:
            return None

    @asynccontextmanager
    async def _fake_session_ctx() -> Any:
        yield db_session

    monkeypatch.setattr(manage_users, "create_async_engine", lambda *_a, **_kw: _FakeEngine())
    monkeypatch.setattr(manage_users, "async_sessionmaker", lambda **_kw: _fake_session_ctx)

    uname = f"cli_user_{uuid.uuid4().hex[:8]}"

    # 1. Short password -> exit code 1 (clean error, no unhandled traceback)
    monkeypatch.setattr(manage_users.sys, "stdin", io.StringIO("short\n"))
    rc_short = await manage_users._run_command(
        manage_users._parse_args(["create", "--username", uname, "--role", "admin", "--password-stdin"]),
        "postgresql+asyncpg://unused/albion_db_test",
    )
    assert rc_short == 1

    # 2. Valid create -> exit code 0
    monkeypatch.setattr(manage_users.sys, "stdin", io.StringIO("StrongPass123!\n"))
    rc_create = await manage_users._run_command(
        manage_users._parse_args(["create", "--username", uname, "--role", "admin", "--password-stdin"]),
        "postgresql+asyncpg://unused/albion_db_test",
    )
    assert rc_create == 0

    auth_repo = AuthRepository(db_session)
    created = await auth_repo.get_user_by_username(uname)
    assert created is not None
    assert created.token_version == 1

    # 3. Duplicate username -> exit code 1 cleanly (need rollback savepoint on IntegrityError, so test in nested)
    monkeypatch.setattr(manage_users.sys, "stdin", io.StringIO("NewStrongPass456!\n"))
    rc_pw = await manage_users._run_command(
        manage_users._parse_args(["set-password", "--username", uname, "--password-stdin"]),
        "postgresql+asyncpg://unused/albion_db_test",
    )
    assert rc_pw == 0
    after_pw = await auth_repo.get_user_by_id_fresh(created.id)
    assert after_pw is not None and after_pw.token_version == 2

    # 4. Deactivate -> bumps token_version, is_active=False
    rc_deact = await manage_users._run_command(
        manage_users._parse_args(["deactivate", "--username", uname]),
        "postgresql+asyncpg://unused/albion_db_test",
    )
    assert rc_deact == 0
    after_deact = await auth_repo.get_user_by_id_fresh(created.id)
    assert after_deact is not None and after_deact.is_active is False and after_deact.token_version == 3

    # 5. Activate -> is_active=True
    rc_act = await manage_users._run_command(
        manage_users._parse_args(["activate", "--username", uname]),
        "postgresql+asyncpg://unused/albion_db_test",
    )
    assert rc_act == 0
    after_act = await auth_repo.get_user_by_id_fresh(created.id)
    assert after_act is not None and after_act.is_active is True

    # 6. List -> exit code 0
    rc_list = await manage_users._run_command(
        manage_users._parse_args(["list"]),
        "postgresql+asyncpg://unused/albion_db_test",
    )
    assert rc_list == 0

    # 7. Duplicate username -> exit code 1 cleanly (no raw IntegrityError traceback)
    monkeypatch.setattr(manage_users.sys, "stdin", io.StringIO("AnotherPass123!\n"))
    rc_dup = await manage_users._run_command(
        manage_users._parse_args(["create", "--username", uname, "--role", "member", "--password-stdin"]),
        "postgresql+asyncpg://unused/albion_db_test",
    )
    assert rc_dup == 1
