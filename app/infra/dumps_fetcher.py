"""HTTP client for downloading official ``ao-bin-dumps`` catalog and recipe files."""

from __future__ import annotations

import asyncio
import io
import json
import tempfile
from typing import Any

import httpx

from app.core.math_engine.recipe_parser import parse_items_xml_recipes
from app.core.math_engine.types import CraftRecipeSpec

ITEMS_JSON_URL = "https://raw.githubusercontent.com/ao-data/ao-bin-dumps/master/formatted/items.json"
WORLD_TXT_URL = "https://raw.githubusercontent.com/ao-data/ao-bin-dumps/master/formatted/world.txt"
ITEMS_XML_URL = "https://raw.githubusercontent.com/ao-data/ao-bin-dumps/master/items.xml"

_SPOOL_MAX_BYTES = 2 * 1024 * 1024
_KEEP_LOCALES = ("EN-US", "RU-RU")


def _slim_items_json_object(obj: dict[str, Any]) -> dict[str, Any]:
    """Drop unused ``LocalizedDescriptions`` and non-EN/RU locales during JSON decode to bound RAM."""
    if "UniqueName" in obj:
        return {
            "UniqueName": obj.get("UniqueName"),
            "Index": obj.get("Index"),
            "LocalizedNames": obj.get("LocalizedNames"),
        }
    return {locale: obj[locale] for locale in _KEEP_LOCALES if locale in obj}


def _parse_items_json_stream(spool: Any) -> list[dict[str, Any]]:
    text_stream = io.TextIOWrapper(spool, encoding="utf-8")
    try:
        payload = json.load(text_stream, object_hook=_slim_items_json_object)
    finally:
        text_stream.detach()
    if not isinstance(payload, list):
        raise ValueError("Expected JSON list from ao-bin-dumps items.json")
    return [item for item in payload if isinstance(item, dict)]


class DumpsFetcher:
    """Async fetcher for ``items.json``, ``world.txt``, and streaming ``items.xml``."""

    def __init__(
        self,
        *,
        items_url: str = ITEMS_JSON_URL,
        world_url: str = WORLD_TXT_URL,
        items_xml_url: str = ITEMS_XML_URL,
        timeout_seconds: float = 60.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._items_url = items_url
        self._world_url = world_url
        self._items_xml_url = items_xml_url
        self._timeout = timeout_seconds
        self._transport = transport

    async def fetch_items_json(self) -> list[dict[str, Any]]:
        """Stream ``formatted/items.json`` to a spooled temp file and decode only EN/RU catalog fields."""
        with tempfile.SpooledTemporaryFile(max_size=_SPOOL_MAX_BYTES, mode="w+b") as spool:
            async with (
                httpx.AsyncClient(timeout=self._timeout, follow_redirects=True, transport=self._transport) as client,
                client.stream("GET", self._items_url) as response,
            ):
                response.raise_for_status()
                async for chunk in response.aiter_bytes(chunk_size=65_536):
                    spool.write(chunk)
            spool.seek(0)
            return await asyncio.to_thread(_parse_items_json_stream, spool)

    async def fetch_world_txt(self) -> str:
        """Download ``formatted/world.txt`` as UTF-8 text."""
        async with httpx.AsyncClient(timeout=self._timeout, follow_redirects=True, transport=self._transport) as client:
            response = await client.get(self._world_url)
            response.raise_for_status()
            return response.text

    async def fetch_items_xml_recipes(self) -> list[CraftRecipeSpec]:
        """Stream ``items.xml`` to a bounded spooled temp file and parse recipes with < 25 MB RAM."""
        with tempfile.SpooledTemporaryFile(max_size=_SPOOL_MAX_BYTES, mode="w+b") as spool:
            async with (
                httpx.AsyncClient(timeout=self._timeout, follow_redirects=True, transport=self._transport) as client,
                client.stream("GET", self._items_xml_url) as response,
            ):
                response.raise_for_status()
                async for chunk in response.aiter_bytes(chunk_size=65_536):
                    spool.write(chunk)
            spool.seek(0)
            return await asyncio.to_thread(parse_items_xml_recipes, spool)  # type: ignore[arg-type]
