from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import EditMessageText
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.catalog_parser import CatalogItemRecord, CatalogLocationRecord
from app.repositories.catalog_repo import CatalogRepository
from app.repositories.tracking_repo import TrackingRepository
from app.schemas.events import CompetingOrderSummary, OutbidAlertEvent, TrackedResolvedEvent
from app.schemas.tracking import TrackedOrderCreate, TrackedOrderUpdate
from app.services.order_watcher_service import TrackedOrderService
from app.workers.tg.sender import ThrottledTelegramSender
from app.workers.tg_notifier import TgNotifierService
from tests.conftest import FakeEventBus

pytestmark = pytest.mark.integration


class FakeTelegramBot:
    """In-memory Telegram Bot double capturing sends, edits, and deletes."""

    def __init__(self) -> None:
        self._next_id = 100
        self.sent: list[tuple[int, int, str]] = []
        self.edited: list[tuple[int, int, str]] = []
        self.deleted: list[tuple[int, int]] = []
        self.fail_edit_ids: set[tuple[int, int]] = set()

    async def send_message(
        self,
        chat_id: int,
        text: str,
        *,
        parse_mode: str | None = None,
        reply_markup: Any = None,
    ) -> Any:
        self._next_id += 1
        self.sent.append((chat_id, self._next_id, text))
        return SimpleNamespace(message_id=self._next_id)

    async def edit_message_text(
        self,
        text: str,
        *,
        chat_id: int,
        message_id: int,
        parse_mode: str | None = None,
        reply_markup: Any = None,
    ) -> Any:
        if (chat_id, message_id) in self.fail_edit_ids:
            raise TelegramBadRequest(
                method=EditMessageText(chat_id=chat_id, message_id=message_id, text=text),
                message="Bad Request: message to edit not found",
            )
        self.edited.append((chat_id, message_id, text))
        return True

    async def delete_message(self, *, chat_id: int, message_id: int) -> bool:
        self.deleted.append((chat_id, message_id))
        return True


async def test_tg_notifier_broadcast_repeat_edit_pause_and_cross_chat_delete(
    db_session: AsyncSession, fake_event_bus: FakeEventBus
) -> None:
    @asynccontextmanager
    async def session_factory() -> Any:
        yield db_session

    catalog = CatalogRepository(db_session)
    await catalog.upsert_items(
        [
            CatalogItemRecord(
                unique_name="T5_SOUL",
                albion_index=555,
                name_en="Adept's Soul",
                name_ru="Душа знатока",
                tier=5,
                enchant=0,
                category="token",
            )
        ]
    )
    await catalog.upsert_locations([CatalogLocationRecord(location_id="3008", name="Martlock", is_black_market=False)])

    tracking = TrackingRepository(db_session)
    service = TrackedOrderService(tracking, fake_event_bus)
    order = await service.create_order(
        TrackedOrderCreate(
            item_id="T5_SOUL",
            location_id="3008",
            quality=1,
            auction_type="request",
            my_price=2450,
            character_name="CraftAlt",
        )
    )
    now = datetime(2026, 12, 22, 2, 0, tzinfo=UTC)
    await tracking.mark_outbid_notified(
        tracked_id=order.id,
        competitor_order_id=9001,
        competitor_price=2451,
        competitor_amount=10,
        notified_at=now,
        expected_my_price=2450,
        auction_type="request",
    )

    bot = FakeTelegramBot()
    sender = ThrottledTelegramSender(bot, min_interval_seconds=0.0, per_chat_min_interval_seconds=0.0)
    notifier = TgNotifierService(
        session_factory=session_factory,  # type: ignore[arg-type]
        sender=sender,
        allowed_chat_ids=[111, 222],
    )

    # 1. First outbid -> sends new message to BOTH personal chats and stores message_ids in DB.
    evt1 = OutbidAlertEvent(
        tracked_order_id=order.id,
        item_id="T5_SOUL",
        location_id="3008",
        quality=1,
        auction_type="request",
        character_name="CraftAlt",
        my_price=2450,
        competitor_price=2451,
        competitor_amount=10,
        competitor_order_id=9001,
        diff=1,
        outbid_count=1,
        total_competitors_count=1,
        total_competitors_amount=10,
        competitors=[CompetingOrderSummary(order_id=9001, unit_price=2451, amount=10, quality=1, diff=1)],
        source="aodp_nats",
        detected_at=now,
    )
    assert await notifier.handle_outbid_event_bytes(evt1.model_dump_json().encode("utf-8")) == 2
    assert len(bot.sent) == 2
    assert {c for c, _, _ in bot.sent} == {111, 222}
    assert "Душа знатока" in bot.sent[0][2]
    assert "CraftAlt" in bot.sent[0][2]

    stored_alerts = await tracking.get_alerts_for_order(order.id)
    msg_map = {a.chat_id: a.message_id for a in stored_alerts}
    assert set(msg_map.keys()) == {111, 222}

    # 2. Second outbid -> EDITS same message_ids in BOTH chats showing "Перебито уже 2 раз".
    evt2 = evt1.model_copy(
        update={
            "outbid_count": 2,
            "total_competitors_count": 2,
            "total_competitors_amount": 35,
            "competitor_price": 2455,
            "competitors": [
                CompetingOrderSummary(order_id=9002, unit_price=2455, amount=25, quality=1, diff=5),
                CompetingOrderSummary(order_id=9001, unit_price=2451, amount=10, quality=1, diff=1),
            ],
        }
    )
    assert await notifier.handle_outbid_event_bytes(evt2.model_dump_json().encode("utf-8")) == 2
    assert len(bot.sent) == 2  # NO new messages!
    assert len(bot.edited) == 2
    assert {(c, m) for c, m, _ in bot.edited} == {(111, msg_map[111]), (222, msg_map[222])}
    assert "Перебито уже <b>2</b> раз" in bot.edited[0][2]

    # 3. Chat 222 pauses personally -> silent EDIT keeps its existing card in sync (no new push message).
    await tracking.set_chat_paused(chat_id=222, is_paused=True, now=now)
    bot.fail_edit_ids.add((111, msg_map[111]))  # Simulate manual delete in chat 111 -> re-sends fresh card.
    evt3 = evt2.model_copy(update={"outbid_count": 3})
    assert await notifier.handle_outbid_event_bytes(evt3.model_dump_json().encode("utf-8")) == 2
    assert len(bot.sent) == 3 and bot.sent[-1][0] == 111
    assert bot.edited[-1][0] == 222 and "Перебито уже <b>3</b> раз" in bot.edited[-1][2]
    updated_alerts = {a.chat_id: a.message_id for a in await tracking.get_alerts_for_order(order.id)}
    assert updated_alerts[111] == bot.sent[-1][1]

    # 4. Resolving via reprice deletes cards in BOTH chats and clears tracked_order_alerts.
    _, resolved = await service.update_order(order.id, TrackedOrderUpdate(my_price=2460), now=now)
    assert resolved is not None
    closed_count = await notifier.handle_resolved_event_bytes(
        TrackedResolvedEvent(
            tracked_order_id=order.id,
            reason=resolved.reason,
            new_price=resolved.new_price,
            resolved_at=now,
        )
        .model_dump_json()
        .encode("utf-8")
    )
    assert closed_count == 2
    assert set(bot.deleted) == {(111, updated_alerts[111]), (222, updated_alerts[222])}
    assert await tracking.get_alerts_for_order(order.id) == []

    # 5. Malformed payloads are ignored without crashing.
    assert await notifier.handle_outbid_event_bytes(b"{broken") == 0
    assert await notifier.handle_resolved_event_bytes(b"{broken") == 0


async def test_alert_inline_button_callbacks_reprice_and_ignore(
    db_session: AsyncSession, fake_event_bus: FakeEventBus
) -> None:
    from unittest.mock import AsyncMock

    from aiogram import Bot
    from aiogram.types import CallbackQuery, Chat, Message, Update, User

    from app.schemas.events import SUBJECT_TRACKED_CHANGED, SUBJECT_TRACKED_RESOLVED
    from app.workers.tg.callbacks import AlertActionCB
    from app.workers.tg_notifier import build_dispatcher

    @asynccontextmanager
    async def session_factory() -> Any:
        yield db_session

    repo = TrackingRepository(db_session)
    order = await repo.create(
        TrackedOrderCreate(
            item_id="T6_RUNE",
            location_id="3008",
            quality=1,
            auction_type="request",
            my_price=2450,
        ),
        location_id="3008",
    )
    dp = build_dispatcher(
        session_factory=session_factory,  # type: ignore[arg-type]
        event_bus=fake_event_bus,
        allowed_chat_ids=[111],
    )
    bot = AsyncMock(spec=Bot)
    now = datetime(2026, 12, 22, 2, 0, tzinfo=UTC)
    await repo.mark_outbid_notified(
        tracked_id=order.id,
        competitor_order_id=777,
        competitor_price=2459,
        competitor_amount=1,
        notified_at=now,
        expected_my_price=2450,
        auction_type="request",
    )

    def _make_cb_update(update_id: int, chat_id: int, data: str) -> Update:
        user = User(id=chat_id, is_bot=False, first_name="Tester")
        chat = Chat(id=chat_id, type="private")
        msg = Message(message_id=update_id, date=now, chat=chat, text="alert")
        cb = CallbackQuery(
            id=f"cb-{update_id}",
            from_user=user,
            chat_instance="ci",
            data=data,
            message=msg,
        )
        return Update(update_id=update_id, callback_query=cb)

    # Unauthorized chat callback is silently ignored by AllowedChatsMiddleware.
    await dp.feed_update(bot, _make_cb_update(1, 999, AlertActionCB(action="r1", tid=order.id.hex, price=2460).pack()))
    refreshed_unauth = await repo.get_by_id(order.id)
    assert refreshed_unauth is not None and refreshed_unauth.my_price == 2450

    # Authorized chat clicks [Переставил +1 (2460)].
    await dp.feed_update(bot, _make_cb_update(2, 111, AlertActionCB(action="r1", tid=order.id.hex, price=2460).pack()))
    refreshed = await repo.get_by_id(order.id)
    assert refreshed is not None and refreshed.my_price == 2460 and refreshed.status == "active"

    # Authorized chat clicks [Не отслеживать].
    await dp.feed_update(bot, _make_cb_update(3, 111, AlertActionCB(action="ig", tid=order.id.hex, price=0).pack()))
    ignored = await repo.get_by_id(order.id)
    assert ignored is not None and ignored.status == "ignored"

    subjects = [s for s, _ in fake_event_bus.published]
    assert SUBJECT_TRACKED_CHANGED in subjects
    assert SUBJECT_TRACKED_RESOLVED in subjects
