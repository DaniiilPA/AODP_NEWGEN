"""Security middleware restricting Telegram bot access to whitelisted chats."""

from collections.abc import Awaitable, Callable
from typing import Any

from aiogram import BaseMiddleware
from aiogram.types import CallbackQuery, Message, TelegramObject


class AllowedChatsMiddleware(BaseMiddleware):
    """Silently ignore any incoming update whose chat ID is not in ``allowed_chat_ids``."""

    def __init__(self, allowed_chat_ids: frozenset[int]) -> None:
        self._allowed = allowed_chat_ids

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        chat_id: int | None = None
        if isinstance(event, Message):
            chat_id = event.chat.id
        elif isinstance(event, CallbackQuery) and isinstance(event.message, Message):
            chat_id = event.message.chat.id

        if chat_id is None or chat_id not in self._allowed:
            return None
        return await handler(event, data)
