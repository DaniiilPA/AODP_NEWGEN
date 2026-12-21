import json
from collections.abc import AsyncGenerator
from pathlib import Path

import httpx
import pytest
from freezegun import freeze_time
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.db.session import get_db_session
from app.main import create_app
from tests.conftest import FakeEventBus

pytestmark = pytest.mark.integration

FIXTURES_DIR = Path(__file__).resolve().parents[1] / "fixtures"


async def test_ingest_then_read_orderbook_end_to_end(db_session: AsyncSession, fake_event_bus: FakeEventBus) -> None:
    app = create_app(event_bus=fake_event_bus)

    async def _override_session() -> AsyncGenerator[AsyncSession, None]:
        yield db_session

    app.dependency_overrides[get_db_session] = _override_session

    orders_fixture = json.loads((FIXTURES_DIR / "http_marketorders_ingest.json").read_text(encoding="utf-8"))

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        with freeze_time("2026-12-21T21:00:00Z"):
            ingest_resp = await client.post(f"/{settings.INGEST_SECRET}/marketorders.ingest", json=orders_fixture)
            assert ingest_resp.status_code == 200

            book_resp = await client.get(
                "/api/v1/market/orderbook",
                params={"item_id": "T6_ARMOR_PLATE_HELL@3", "location_id": "1002", "quality": 4},
            )
        assert book_resp.status_code == 200
        book = book_resp.json()
        assert book["best_buy"] == 738_769
        assert book["best_sell"] is None
        assert book["spread"] is None
        assert len(book["buy_orders"]) > 0
