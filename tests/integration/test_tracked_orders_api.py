import uuid
from collections.abc import AsyncGenerator

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies import get_event_bus
from app.core.config import settings
from app.db.session import get_db_session
from app.main import create_app
from app.schemas.events import SUBJECT_TRACKED_CHANGED
from tests.conftest import FakeEventBus

pytestmark = pytest.mark.integration


async def _make_client(db_session: AsyncSession, fake_event_bus: FakeEventBus) -> httpx.AsyncClient:
    app = create_app(event_bus=fake_event_bus)

    async def _override_session() -> AsyncGenerator[AsyncSession, None]:
        yield db_session

    app.dependency_overrides[get_db_session] = _override_session
    app.dependency_overrides[get_event_bus] = lambda: fake_event_bus
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


async def test_tracked_orders_crud_and_conflict_handling(
    db_session: AsyncSession, fake_event_bus: FakeEventBus
) -> None:
    async with await _make_client(db_session, fake_event_bus) as client:
        create_resp = await client.post(
            "/api/v1/tracked-orders",
            json={
                "item_id": "T5_RELIC",
                "location_id": "7",  # normalized to "0007"
                "quality": 1,
                "auction_type": "request",
                "my_price": 1000,
                "my_amount": 50,
                "my_order_id": 5001,
            },
        )
        assert create_resp.status_code == 201
        created = create_resp.json()
        tid = created["id"]
        assert created["location_id"] == "0007"
        assert created["origin"] == "manual"
        assert created["status"] == "active"

        # Duplicate my_order_id must return 409.
        dup = await client.post(
            "/api/v1/tracked-orders",
            json={
                "item_id": "T5_RELIC",
                "location_id": "0007",
                "auction_type": "request",
                "my_price": 1001,
                "my_order_id": 5001,
            },
        )
        assert dup.status_code == 409

        # List + filter
        listed = await client.get("/api/v1/tracked-orders", params={"location_id": "0007"})
        assert listed.status_code == 200
        assert len(listed.json()) == 1

        # Update price + mute + clear mute
        patched = await client.patch(
            f"/api/v1/tracked-orders/{tid}",
            json={"my_price": 1010, "muted_until": "2027-01-01T00:00:00"},
        )
        assert patched.status_code == 200
        assert patched.json()["my_price"] == 1010
        assert patched.json()["muted_until"] is not None

        unmuted = await client.patch(f"/api/v1/tracked-orders/{tid}", json={"clear_mute": True})
        assert unmuted.status_code == 200
        assert unmuted.json()["muted_until"] is None

        # Delete & 404
        deleted = await client.delete(f"/api/v1/tracked-orders/{tid}")
        assert deleted.status_code == 204
        missing = await client.get(f"/api/v1/tracked-orders/{uuid.uuid4()}")
        assert missing.status_code == 404

    assert any(subj == SUBJECT_TRACKED_CHANGED for subj, _ in fake_event_bus.published)


async def test_myorders_ingest_full_snapshot_preserves_manual_orders(
    db_session: AsyncSession, fake_event_bus: FakeEventBus
) -> None:
    async with await _make_client(db_session, fake_event_bus) as client:
        manual = await client.post(
            "/api/v1/tracked-orders",
            json={
                "item_id": "T4_BAG",
                "location_id": "0007",
                "auction_type": "request",
                "my_price": 5000,
            },
        )
        assert manual.status_code == 201
        manual_id = manual.json()["id"]

        snap1 = await client.post(
            f"/{settings.INGEST_SECRET}/myorders.ingest",
            json={
                "AuctionType": "request",
                "IsFullSnapshot": True,
                "CharacterName": "MainChar",
                "LocationId": "3005",
                "Orders": [
                    {
                        "Id": 7001,
                        "ItemTypeId": "T6_RUNE",
                        "LocationId": "3005",
                        "QualityLevel": 1,
                        "EnchantmentLevel": 0,
                        "UnitPriceSilver": 24_500_000,  # my_client ÷ 10_000 -> 2450 silver
                        "Amount": 100,
                        "AuctionType": "request",
                        "Expires": "2027-01-20T12:00:00",
                    },
                    {
                        "Id": 7002,
                        "ItemTypeId": "T7_RUNE",
                        "LocationId": "3005",
                        "QualityLevel": 1,
                        "EnchantmentLevel": 0,
                        "UnitPriceSilver": 50_000_000,  # 5000 silver
                        "Amount": 20,
                        "AuctionType": "request",
                        "Expires": "2027-01-20T12:00:00",
                    },
                ],
            },
        )
        assert snap1.status_code == 200
        assert snap1.json()["synced"] == 2
        assert snap1.json()["closed"] == 0

        # Second full snapshot removes 7002 -> only auto_sync 7002 becomes done, manual order stays active.
        snap2 = await client.post(
            f"/{settings.INGEST_SECRET}/myorders.ingest",
            json={
                "AuctionType": "request",
                "IsFullSnapshot": True,
                "CharacterName": "MainChar",
                "LocationId": "3005",
                "Orders": [
                    {
                        "Id": 7001,
                        "ItemTypeId": "T6_RUNE",
                        "LocationId": "3005",
                        "QualityLevel": 1,
                        "EnchantmentLevel": 0,
                        "UnitPriceSilver": 24_600_000,  # price updated -> 2460 silver
                        "Amount": 100,
                        "AuctionType": "request",
                        "Expires": "2027-01-20T12:00:00",
                    }
                ],
            },
        )
        assert snap2.status_code == 200
        assert snap2.json()["synced"] == 1
        assert snap2.json()["closed"] == 1

        all_orders = (await client.get("/api/v1/tracked-orders")).json()
        by_order_id = {o["my_order_id"]: o for o in all_orders if o["my_order_id"] is not None}
        assert by_order_id[7001]["my_price"] == 2460
        assert by_order_id[7001]["status"] == "active"
        assert by_order_id[7002]["status"] == "done"

        manual_after = (await client.get(f"/api/v1/tracked-orders/{manual_id}")).json()
        assert manual_after["status"] == "active"
