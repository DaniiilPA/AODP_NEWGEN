import json
from collections.abc import AsyncGenerator
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies import get_event_bus, get_ingest_service
from app.core.config import settings
from app.db.models.catalog import Item
from app.db.models.market import GoldPrice, MarketHistory, MarketOrder
from app.db.session import get_db_session
from app.main import create_app
from app.schemas.events import SUBJECT_HISTORY_UPSERTED, SUBJECT_ORDER_UPSERTED
from tests.conftest import FakeEventBus

pytestmark = pytest.mark.integration

FIXTURES_DIR = Path(__file__).resolve().parents[1] / "fixtures"


async def _make_client(db_session: AsyncSession, fake_event_bus: FakeEventBus) -> httpx.AsyncClient:
    app = create_app(event_bus=fake_event_bus)

    async def _override_session() -> AsyncGenerator[AsyncSession, None]:
        yield db_session

    app.dependency_overrides[get_db_session] = _override_session
    app.dependency_overrides[get_event_bus] = lambda: fake_event_bus
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


async def test_health_and_readiness_endpoints(db_session: AsyncSession, fake_event_bus: FakeEventBus) -> None:
    async with await _make_client(db_session, fake_event_bus) as client:
        assert (await client.get("/health")).json() == {"status": "ok"}
        ready = await client.get("/health/ready")
        assert ready.status_code == 200
        assert ready.json() == {"status": "ready"}

    # Readiness must return 503 when DB ping fails.
    class FailingIngestService:
        async def ping_db(self) -> None:
            raise RuntimeError("db down")

    app = create_app(event_bus=fake_event_bus)
    app.dependency_overrides[get_ingest_service] = lambda: FailingIngestService()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        unready = await client.get("/health/ready")
        assert unready.status_code == 503


async def test_ingest_security_and_body_limits(db_session: AsyncSession, fake_event_bus: FakeEventBus) -> None:
    async with await _make_client(db_session, fake_event_bus) as client:
        bad = await client.post("/wrong-secret/marketorders.ingest", json={"Orders": []})
        assert bad.status_code == 403

        non_ascii = await client.post("/секрет/marketorders.ingest", json={"Orders": []})
        assert non_ascii.status_code == 403

        oversized = await client.post(
            f"/{settings.INGEST_SECRET}/marketorders.ingest",
            content=b"{}",
            headers={"content-type": "application/json", "content-length": str(settings.INGEST_MAX_BODY_BYTES + 1)},
        )
        assert oversized.status_code == 413

        # Streaming body overflow without a lying Content-Length header.
        async def _huge_stream() -> AsyncGenerator[bytes, None]:
            chunk = b"a" * (1024 * 1024)
            for _ in range(6):
                yield chunk

        stream_overflow = await client.post(
            f"/{settings.INGEST_SECRET}/marketorders.ingest",
            content=_huge_stream(),
            headers={"content-type": "application/json"},
        )
        assert stream_overflow.status_code == 413

        bad_json = await client.post(
            f"/{settings.INGEST_SECRET}/marketorders.ingest",
            content=b"{broken",
            headers={"content-type": "application/json"},
        )
        assert bad_json.status_code == 400

        invalid_schema = await client.post(
            f"/{settings.INGEST_SECRET}/marketorders.ingest",
            json={"Orders": [{"Id": "not-an-int"}]},
        )
        assert invalid_schema.status_code == 422

        myorders_resp = await client.post(
            f"/{settings.INGEST_SECRET}/myorders.ingest",
            json={"AuctionType": "request", "IsFullSnapshot": True, "Orders": []},
        )
        assert myorders_resp.status_code == 200
        assert myorders_resp.json()["received"] == 0


async def test_ingest_real_http_fixtures_and_gold(db_session: AsyncSession, fake_event_bus: FakeEventBus) -> None:
    # Seed item index 3787 so HTTP markethistories.ingest can resolve AlbionId -> unique_name.
    db_session.add(Item(unique_name="T6_ARMOR_PLATE_HELL@3", albion_index=3787, name_en="Master's Demon Armor"))
    await db_session.flush()

    from freezegun import freeze_time

    orders_fixture = json.loads((FIXTURES_DIR / "http_marketorders_ingest.json").read_text(encoding="utf-8"))
    history_fixture = json.loads((FIXTURES_DIR / "http_markethistories_ingest.json").read_text(encoding="utf-8"))

    with freeze_time("2026-12-21T20:00:00Z"):
        async with await _make_client(db_session, fake_event_bus) as client:
            r_orders = await client.post(f"/{settings.INGEST_SECRET}/marketorders.ingest", json=orders_fixture)
            assert r_orders.status_code == 200
            body = r_orders.json()
            assert body["accepted"] == len(orders_fixture["Orders"])
            assert body["skipped"] == 0

            stored = await db_session.get(MarketOrder, orders_fixture["Orders"][0]["Id"])
            assert stored is not None
            assert stored.unit_price == 738_769
            assert stored.source == "my_client"
            assert stored.location_id == "1002"
            assert any(subj == SUBJECT_ORDER_UPSERTED for subj, _ in fake_event_bus.published)

            r_hist = await client.post(f"/{settings.INGEST_SECRET}/markethistories.ingest", json=history_fixture)
            assert r_hist.status_code == 200
            assert r_hist.json()["accepted"] == 9
            assert any(subj == SUBJECT_HISTORY_UPSERTED for subj, _ in fake_event_bus.published)

            # Unresolved AlbionId skips gracefully without crashing HTTP ingest.
            unresolved = {**history_fixture, "AlbionId": 999999}
            r_unresolved = await client.post(f"/{settings.INGEST_SECRET}/markethistories.ingest", json=unresolved)
            assert r_unresolved.status_code == 200
            assert r_unresolved.json()["accepted"] == 0
            assert r_unresolved.json()["skipped"] == 1

            r_gold = await client.post(
                f"/{settings.INGEST_SECRET}/goldprices.ingest",
                json={"Price": 7555, "Timestamp": "2026-12-21T19:00:00Z"},
            )
            assert r_gold.status_code == 200
            assert r_gold.json()["accepted"] == 1

            # Gold price UPSERT idempotency updates price in place.
            r_gold_upd = await client.post(
                f"/{settings.INGEST_SECRET}/goldprices.ingest",
                json={"Price": 7600, "Timestamp": "2026-12-21T19:00:00Z"},
            )
            assert r_gold_upd.status_code == 200

    # Verify history row persisted cleanly with 5-column PK including timescale=0.
    hist_row = await db_session.get(
        MarketHistory,
        ("T6_ARMOR_PLATE_HELL@3", "1002", 4, 0, datetime(2026, 12, 21, 18, 0, tzinfo=UTC)),
    )
    assert hist_row is not None
    assert hist_row.avg_price == 900_942

    gold_row = await db_session.get(GoldPrice, datetime(2026, 12, 21, 19, 0, tzinfo=UTC))
    assert gold_row is not None
    assert gold_row.price == 7600
