"""Rate-limited Telegram sender with per-chat pacing, network retries, and >48h fallbacks."""

from __future__ import annotations

import asyncio
import logging
from typing import Protocol

from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramNetworkError,
    TelegramRetryAfter,
    TelegramServerError,
)
from aiogram.types import InlineKeyboardMarkup, Message

logger = logging.getLogger(__name__)


class TelegramBotLike(Protocol):
    """Minimal subset of ``aiogram.Bot`` used by ``ThrottledTelegramSender``."""

    async def send_message(
        self,
        chat_id: int,
        text: str,
        *,
        parse_mode: str | None = None,
        reply_markup: InlineKeyboardMarkup | None = None,
    ) -> Message: ...

    async def edit_message_text(
        self,
        text: str,
        *,
        chat_id: int,
        message_id: int,
        parse_mode: str | None = None,
        reply_markup: InlineKeyboardMarkup | None = None,
    ) -> Message | bool: ...

    async def delete_message(self, *, chat_id: int, message_id: int) -> bool: ...


class ThrottledTelegramSender:
    """Per-chat paced outbound Telegram sender that never holds locks during HTTP I/O."""

    def __init__(
        self,
        bot: TelegramBotLike,
        *,
        min_interval_seconds: float = 0.05,
        per_chat_min_interval_seconds: float = 0.2,
        max_retries: int = 3,
        network_retry_base_seconds: float = 0.5,
    ) -> None:
        self._bot = bot
        self._min_interval = min_interval_seconds
        self._per_chat_min_interval = per_chat_min_interval_seconds
        self._max_retries = max_retries
        self._network_retry_base = network_retry_base_seconds
        self._pace_lock = asyncio.Lock()
        self._next_allowed_global: float = 0.0
        self._next_allowed_by_chat: dict[int, float] = {}

    async def _pace(self, chat_id: int) -> None:
        """Reserve a send slot without blocking other chats during network I/O."""
        while True:
            async with self._pace_lock:
                now = asyncio.get_running_loop().time()
                global_wait = self._next_allowed_global - now
                chat_wait = self._next_allowed_by_chat.get(chat_id, 0.0) - now
                wait_for = max(global_wait, chat_wait, 0.0)
                if wait_for <= 0.0:
                    self._next_allowed_global = now + self._min_interval
                    self._next_allowed_by_chat[chat_id] = now + self._per_chat_min_interval
                    return
            await asyncio.sleep(wait_for)

    async def _push_retry_after(self, chat_id: int, retry_after: float) -> float:
        """Advance chat pacing deadline so sibling coroutines do not immediately hit 429 again."""
        delay = max(float(retry_after) + 0.1, 0.0)
        async with self._pace_lock:
            target = asyncio.get_running_loop().time() + delay
            if target > self._next_allowed_by_chat.get(chat_id, 0.0):
                self._next_allowed_by_chat[chat_id] = target
        return delay

    def _backoff(self, attempt: int) -> float:
        return float(min(self._network_retry_base * (2**attempt), 3.0))

    async def send_html(
        self,
        *,
        chat_id: int,
        text: str,
        reply_markup: InlineKeyboardMarkup | None = None,
    ) -> int:
        """Send an HTML message and return its ``message_id``."""
        for attempt in range(self._max_retries + 1):
            try:
                await self._pace(chat_id)
                msg = await self._bot.send_message(
                    chat_id=chat_id,
                    text=text,
                    parse_mode="HTML",
                    reply_markup=reply_markup,
                )
                return int(msg.message_id)
            except TelegramRetryAfter as exc:
                if attempt >= self._max_retries:
                    raise
                delay = await self._push_retry_after(chat_id, exc.retry_after)
                logger.warning("Telegram 429 RetryAfter=%ss on send_message; sleeping.", exc.retry_after)
                await asyncio.sleep(delay)
            except (TelegramNetworkError, TelegramServerError, TimeoutError, OSError) as exc:
                if attempt >= self._max_retries:
                    raise
                delay = self._backoff(attempt)
                logger.warning("Transient Telegram error on send_message (%s); retrying in %.2fs.", exc, delay)
                await asyncio.sleep(delay)
        raise RuntimeError("Unreachable retry loop exit")

    async def edit_html(
        self,
        *,
        chat_id: int,
        message_id: int,
        text: str,
        reply_markup: InlineKeyboardMarkup | None = None,
    ) -> int | None:
        """Edit an existing message; returns ``None`` if message no longer exists."""
        for attempt in range(self._max_retries + 1):
            try:
                await self._pace(chat_id)
                await self._bot.edit_message_text(
                    text=text,
                    chat_id=chat_id,
                    message_id=message_id,
                    parse_mode="HTML",
                    reply_markup=reply_markup,
                )
                return message_id
            except TelegramRetryAfter as exc:
                if attempt >= self._max_retries:
                    raise
                delay = await self._push_retry_after(chat_id, exc.retry_after)
                logger.warning("Telegram 429 RetryAfter=%ss on edit_message_text; sleeping.", exc.retry_after)
                await asyncio.sleep(delay)
            except (TelegramNetworkError, TelegramServerError, TimeoutError, OSError) as exc:
                if attempt >= self._max_retries:
                    raise
                delay = self._backoff(attempt)
                logger.warning("Transient Telegram error on edit_message_text (%s); retrying in %.2fs.", exc, delay)
                await asyncio.sleep(delay)
            except TelegramBadRequest as exc:
                err_text = str(exc).lower()
                if "message is not modified" in err_text:
                    return message_id
                if "message to edit not found" in err_text or "message_id_invalid" in err_text:
                    return None
                logger.warning("TelegramBadRequest editing chat=%s msg=%s: %s", chat_id, message_id, exc)
                return None
        return None

    async def delete_or_close(
        self,
        *,
        chat_id: int,
        message_id: int,
        fallback_text: str,
    ) -> None:
        """Delete an alert card, falling back to editing it when >48h old."""
        for attempt in range(self._max_retries + 1):
            try:
                await self._pace(chat_id)
                await self._bot.delete_message(chat_id=chat_id, message_id=message_id)
                return
            except TelegramRetryAfter as exc:
                if attempt >= self._max_retries:
                    raise
                delay = await self._push_retry_after(chat_id, exc.retry_after)
                logger.warning("Telegram 429 RetryAfter=%ss on delete_message; sleeping.", exc.retry_after)
                await asyncio.sleep(delay)
            except (TelegramNetworkError, TelegramServerError, TimeoutError, OSError) as exc:
                if attempt >= self._max_retries:
                    raise
                delay = self._backoff(attempt)
                logger.warning("Transient Telegram error on delete_message (%s); retrying in %.2fs.", exc, delay)
                await asyncio.sleep(delay)
            except TelegramForbiddenError as exc:
                logger.warning("Chat %s is unreachable on delete_message (%s); treating card as closed.", chat_id, exc)
                return
            except TelegramBadRequest as exc:
                err_text = str(exc).lower()
                if "message to delete not found" in err_text or "chat not found" in err_text:
                    if "chat not found" in err_text:
                        logger.warning("Chat %s not found on delete_message; treating card as closed.", chat_id)
                    return
                logger.info(
                    "Falling back to edit after delete_message failed (chat=%s msg=%s): %s",
                    chat_id,
                    message_id,
                    exc,
                )
                await self.edit_html(
                    chat_id=chat_id,
                    message_id=message_id,
                    text=fallback_text,
                    reply_markup=None,
                )
                return
