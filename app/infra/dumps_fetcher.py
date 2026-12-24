"""HTTP client for downloading official ``ao-bin-dumps`` catalog files."""

import json
from typing import Any

import httpx

ITEMS_JSON_URL = "https://raw.githubusercontent.com/ao-data/ao-bin-dumps/master/formatted/items.json"
WORLD_TXT_URL = "https://raw.githubusercontent.com/ao-data/ao-bin-dumps/master/formatted/world.txt"


class DumpsFetcher:
    """Async fetcher for ``items.json`` and ``world.txt`` from GitHub."""

    def __init__(
        self,
        *,
        items_url: str = ITEMS_JSON_URL,
        world_url: str = WORLD_TXT_URL,
        timeout_seconds: float = 60.0,
    ) -> None:
        self._items_url = items_url
        self._world_url = world_url
        self._timeout = timeout_seconds

    async def fetch_items_json(self) -> list[dict[str, Any]]:
        """Download and decode ``formatted/items.json`` without caching ``response._text``."""
        async with httpx.AsyncClient(timeout=self._timeout, follow_redirects=True) as client:
            response = await client.get(self._items_url)
            response.raise_for_status()
            payload = json.loads(response.content)
        if not isinstance(payload, list):
            raise ValueError("Expected JSON list from ao-bin-dumps items.json")
        return [item for item in payload if isinstance(item, dict)]

    async def fetch_world_txt(self) -> str:
        """Download ``formatted/world.txt`` as UTF-8 text."""
        async with httpx.AsyncClient(timeout=self._timeout, follow_redirects=True) as client:
            response = await client.get(self._world_url)
            response.raise_for_status()
            return response.text
