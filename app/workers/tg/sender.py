"""Rate-limited Telegram sender with ``RetryAfter`` and >48h delete fallbacks."""

from __future__ import annotations

import asyncio
import logging
from typing import Protocol

from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter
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
    """Serializes outbound Telegram API calls to avoid hitting flood limits (HTTP 429)."""

    def __init__(
        self,
        bot: TelegramBotLike,
        *,
        min_interval_seconds: float = 0.05,
        max_retries: int = 3,
    ) -> None:
        self._bot = bot
        self._min_interval = min_interval_seconds
        self._max_retries = max_retries
        self._lock = asyncio.Lock()
        self._last_sent: float = 0.0

    async def _pace(self) -> None:
        loop = asyncio.get_running_loop()
        elapsed = loop.time() - self._last_sent
        if elapsed < self._min_interval:
            await asyncio.sleep(self._min_interval - elapsed)
        self._last_sent = loop.time()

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
                async with self._lock:
                    await self._pace()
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
                logger.warning("Telegram 429 RetryAfter=%ss on send_message; sleeping.", exc.retry_after)
                await asyncio.sleep(exc.retry_after + 0.1)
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
                async with self._lock:
                    await self._pace()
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
                logger.warning("Telegram 429 RetryAfter=%ss on edit_message_text; sleeping.", exc.retry_after)
                await asyncio.sleep(exc.retry_after + 0.1)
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
                async with self._lock:
                    await self._pace()
                    await self._bot.delete_message(chat_id=chat_id, message_id=message_id)
                return
            except TelegramRetryAfter as exc:
                if attempt >= self._max_retries:
                    raise
                logger.warning("Telegram 429 RetryAfter=%ss on delete_message; sleeping.", exc.retry_after)
                await asyncio.sleep(exc.retry_after + 0.1)
            except TelegramBadRequest as exc:
                err_text = str(exc).lower()
                if "message to delete not found" in err_text:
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
