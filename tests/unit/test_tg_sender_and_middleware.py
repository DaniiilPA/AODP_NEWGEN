from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramNetworkError, TelegramRetryAfter
from aiogram.methods import DeleteMessage, EditMessageText, SendMessage
from aiogram.types import CallbackQuery, Chat, InaccessibleMessage, Message

from app.workers.tg.middlewares import AllowedChatsMiddleware
from app.workers.tg.sender import ThrottledTelegramSender


@pytest.mark.asyncio
async def test_allowed_chats_middleware_filters_unauthorized() -> None:
    mw = AllowedChatsMiddleware(frozenset({101, 202}))
    handler = AsyncMock(return_value="ok")

    allowed_msg = Message.model_construct(chat=SimpleNamespace(id=101))
    blocked_msg = Message.model_construct(chat=SimpleNamespace(id=999))
    inaccessible = InaccessibleMessage.model_construct(chat=Chat(id=101, type="private"), message_id=1)
    inaccessible_cb = CallbackQuery.model_construct(message=inaccessible)

    assert await mw(handler, allowed_msg, {}) == "ok"
    assert handler.await_count == 1

    assert await mw(handler, blocked_msg, {}) is None
    assert handler.await_count == 1

    # >48h old cards deliver InaccessibleMessage; middleware must still authorize them.
    assert await mw(handler, inaccessible_cb, {}) == "ok"
    assert handler.await_count == 2


@pytest.mark.asyncio
async def test_sender_retries_on_429_network_and_handles_bad_requests() -> None:
    bot = AsyncMock()
    send_method = SendMessage(chat_id=101, text="hi")
    edit_method = EditMessageText(chat_id=101, message_id=5, text="hi")
    del_method = DeleteMessage(chat_id=101, message_id=5)

    bot.send_message.side_effect = [
        TelegramRetryAfter(method=send_method, message="flood", retry_after=0),
        TelegramNetworkError(method=send_method, message="blip"),
        SimpleNamespace(message_id=42),
    ]
    sender = ThrottledTelegramSender(
        bot,
        min_interval_seconds=0.0,
        per_chat_min_interval_seconds=0.0,
        max_retries=2,
        network_retry_base_seconds=0.0,
    )
    msg_id = await sender.send_html(chat_id=101, text="<b>hello</b>")
    assert msg_id == 42
    assert bot.send_message.await_count == 3

    # "message is not modified" -> returns existing message_id without failing.
    bot.edit_message_text.side_effect = TelegramBadRequest(
        method=edit_method, message="Bad Request: message is not modified"
    )
    assert await sender.edit_html(chat_id=101, message_id=42, text="same") == 42

    # "message to edit not found" -> returns None so caller re-sends.
    bot.edit_message_text.side_effect = TelegramBadRequest(
        method=edit_method, message="Bad Request: message to edit not found"
    )
    assert await sender.edit_html(chat_id=101, message_id=42, text="new") is None

    # >48h delete failure falls back to edit_message_text with fallback text.
    bot.delete_message.side_effect = TelegramBadRequest(
        method=del_method, message="Bad Request: message can't be deleted"
    )
    bot.edit_message_text.side_effect = None
    bot.edit_message_text.return_value = True
    await sender.delete_or_close(chat_id=101, message_id=42, fallback_text="✅ Закрыто")
    assert bot.edit_message_text.await_count >= 3

    # TelegramForbiddenError and "chat not found" on delete_or_close return cleanly without raising.
    bot.delete_message.side_effect = TelegramForbiddenError(method=del_method, message="Forbidden: bot was blocked")
    await sender.delete_or_close(chat_id=101, message_id=42, fallback_text="✅ Закрыто")
    bot.delete_message.side_effect = TelegramBadRequest(method=del_method, message="Bad Request: chat not found")
    await sender.delete_or_close(chat_id=101, message_id=42, fallback_text="✅ Закрыто")
