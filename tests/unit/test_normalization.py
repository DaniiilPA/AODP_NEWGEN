import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from app.core.normalization import (
    dotnet_ticks_to_datetime,
    normalize_gold_prices,
    normalize_location_id,
    normalize_market_histories,
    normalize_market_order,
    normalize_price,
    parse_timestamp_utc,
)
from app.schemas.aodp import HttpMarketOrdersUpload, RawMarketHistoryPayload, RawMarketOrderPayload

FIXTURES_DIR = Path(__file__).resolve().parents[1] / "fixtures"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (7, "0007"),
        (2004, "2004"),
        (0, "0000"),
        ("0007", "0007"),
        ("7", "0007"),
        (" 1002 ", "1002"),
        ("3013-Auction2", "3013-Auction2"),
        ("CrystalRealm-CrystalLeague-NonLethal", "CrystalRealm-CrystalLeague-NonLethal"),
        (-1, None),
        ("", None),
        ("   ", None),
        (True, None),
        ("x" * 65, None),
    ],
)
def test_normalize_location_id(raw: str | int, expected: str | None) -> None:
    assert normalize_location_id(raw) == expected


def test_normalize_price_source_scaling() -> None:
    assert normalize_price(111, "aodp_nats") == 111
    assert normalize_price(7_387_690_000, "my_client") == 738_769
    assert normalize_price(7_387_680_000, "my_client") == 738_768
    assert normalize_price(9_999, "my_client") is None
    assert normalize_price(0, "aodp_nats") is None
    assert normalize_price(-100, "aodp_nats") is None
    assert normalize_price(True, "aodp_nats") is None


def test_dotnet_ticks_and_timestamp_parsing() -> None:
    # Verified Stage 0 live timestamp from nats_markethistories_deduped.json.
    assert dotnet_ticks_to_datetime(639334728000000000) == datetime(2026, 12, 21, 18, 0, 0, tzinfo=UTC)
    assert dotnet_ticks_to_datetime(100) is None
    assert dotnet_ticks_to_datetime(True) is None

    assert parse_timestamp_utc("2027-01-20T13:20:46.049312") == datetime(2027, 1, 20, 13, 20, 46, 49312, tzinfo=UTC)
    assert parse_timestamp_utc("2027-01-20T13:20:46Z") == datetime(2027, 1, 20, 13, 20, 46, tzinfo=UTC)
    assert parse_timestamp_utc("not-a-date") is None
    assert parse_timestamp_utc("") is None


def test_stage0_fixture_nats_marketorders_deduped() -> None:
    samples = json.loads((FIXTURES_DIR / "nats_marketorders_deduped.json").read_text(encoding="utf-8"))
    assert len(samples) == 3

    orders = []
    for raw_dict in samples:
        dto = RawMarketOrderPayload.model_validate(raw_dict)
        order = normalize_market_order(
            order_id=dto.Id,
            item_type_id=dto.ItemTypeId,
            location_id=dto.LocationId,
            quality_level=dto.QualityLevel,
            unit_price_silver=dto.UnitPriceSilver,
            amount=dto.Amount,
            auction_type=dto.AuctionType,
            expires=dto.Expires,
            source="aodp_nats",
        )
        assert order is not None
        orders.append(order)

    assert [o.unit_price for o in orders] == [111, 100, 68]
    assert all(o.location_id == "2004" for o in orders)
    assert all(o.source == "aodp_nats" for o in orders)


def test_stage0_fixture_http_marketorders_ingest() -> None:
    raw = json.loads((FIXTURES_DIR / "http_marketorders_ingest.json").read_text(encoding="utf-8"))
    upload = HttpMarketOrdersUpload.model_validate(raw)
    assert len(upload.Orders) > 0

    first = upload.Orders[0]
    second = upload.Orders[1]
    norm_first = normalize_market_order(
        order_id=first.Id,
        item_type_id=first.ItemTypeId,
        location_id=first.LocationId,
        quality_level=first.QualityLevel,
        unit_price_silver=first.UnitPriceSilver,
        amount=first.Amount,
        auction_type=first.AuctionType,
        expires=first.Expires,
        source="my_client",
    )
    norm_second = normalize_market_order(
        order_id=second.Id,
        item_type_id=second.ItemTypeId,
        location_id=second.LocationId,
        quality_level=second.QualityLevel,
        unit_price_silver=second.UnitPriceSilver,
        amount=second.Amount,
        auction_type=second.AuctionType,
        expires=second.Expires,
        source="my_client",
    )
    assert norm_first is not None and norm_second is not None
    assert norm_first.unit_price == 738_769
    assert norm_second.unit_price == 738_768
    assert norm_first.unit_price - norm_second.unit_price == 1
    assert norm_first.location_id == "1002"
    assert norm_first.item_id == "T6_ARMOR_PLATE_HELL@3"


def test_stage0_fixture_nats_markethistories_deduped() -> None:
    samples = json.loads((FIXTURES_DIR / "nats_markethistories_deduped.json").read_text(encoding="utf-8"))
    first = RawMarketHistoryPayload.model_validate(samples[0])
    entries = [(e.ItemAmount, e.SilverAmount, e.Timestamp) for e in first.MarketHistories]
    normalized = normalize_market_histories(
        albion_id=first.AlbionId,
        albion_id_string=first.AlbionIdString,
        location_id=first.LocationId,
        quality_level=first.QualityLevel,
        entries=entries,
        source="aodp_nats",
    )
    assert len(normalized) == len(first.MarketHistories)
    assert normalized[0].item_id == "T4_BUTTER"
    assert normalized[0].location_id == "2004"
    assert normalized[0].avg_price == 390850 // 1232
    assert normalized[0].bucket_timestamp == datetime(2026, 12, 21, 12, 0, 0, tzinfo=UTC)


def test_stage0_fixture_http_markethistories_ingest_requires_resolver() -> None:
    raw = json.loads((FIXTURES_DIR / "http_markethistories_ingest.json").read_text(encoding="utf-8"))
    dto = RawMarketHistoryPayload.model_validate(raw)
    assert dto.AlbionIdString is None
    assert dto.AlbionId == 3787

    entries = [(e.ItemAmount, e.SilverAmount, e.Timestamp) for e in dto.MarketHistories]
    # Without resolver, payload cannot be assigned to an item_id.
    assert (
        normalize_market_histories(
            albion_id=dto.AlbionId,
            albion_id_string=dto.AlbionIdString,
            location_id=dto.LocationId,
            quality_level=dto.QualityLevel,
            entries=entries,
            source="my_client",
        )
        == []
    )

    resolved = normalize_market_histories(
        albion_id=dto.AlbionId,
        albion_id_string=dto.AlbionIdString,
        location_id=dto.LocationId,
        quality_level=dto.QualityLevel,
        entries=entries,
        source="my_client",
        item_id_resolver=lambda idx: {3787: "T6_ARMOR_PLATE_HELL@3"}.get(idx),
    )
    assert len(resolved) == 9
    assert resolved[0].item_id == "T6_ARMOR_PLATE_HELL@3"
    assert resolved[0].location_id == "1002"
    # Second bucket: 4 items, 36037680000 raw -> 3,603,768 whole silver -> 900,942 avg_price.
    assert resolved[1].avg_price == 900_942


def test_normalize_gold_prices_both_formats() -> None:
    single = normalize_gold_prices(price=7500, timestamp="2026-12-21T18:00:00Z", prices=[], timestamps=[])
    assert len(single) == 1
    assert single[0].price == 7500

    parallel = normalize_gold_prices(
        price=None,
        timestamp=None,
        prices=[7500, 0, 7510],
        timestamps=["2026-12-21T18:00:00Z", "2026-12-21T18:05:00Z", "2026-12-21T18:10:00Z"],
    )
    assert [p.price for p in parallel] == [7500, 7510]


def test_normalize_market_order_rejects_invalid_fields() -> None:
    base = {
        "order_id": 100,
        "item_type_id": "T5_RELIC",
        "location_id": "0007",
        "quality_level": 1,
        "unit_price_silver": 1000,
        "amount": 5,
        "auction_type": "request",
        "expires": "2027-01-20T12:00:00",
        "source": "aodp_nats",
    }
    assert normalize_market_order(**{**base, "order_id": 0}) is None  # type: ignore[arg-type]
    assert normalize_market_order(**{**base, "item_type_id": " "}) is None  # type: ignore[arg-type]
    assert normalize_market_order(**{**base, "quality_level": 6}) is None  # type: ignore[arg-type]
    assert normalize_market_order(**{**base, "auction_type": "invalid"}) is None  # type: ignore[arg-type]
    assert normalize_market_order(**{**base, "amount": 0}) is None  # type: ignore[arg-type]
    assert normalize_market_order(**{**base, "expires": "bad"}) is None  # type: ignore[arg-type]
    assert normalize_market_order(**{**base, "expires": "9999-12-31T23:59:59-05:00"}) is None  # type: ignore[arg-type]
    assert normalize_market_order(**{**base, "expires": "0001-01-01T00:00:00+05:00"}) is None  # type: ignore[arg-type]


def test_tracking_schema_enforces_postgres_int_bounds() -> None:
    from pydantic import ValidationError as PydanticValidationError

    from app.schemas.tracking import TrackedOrderCreate, TrackedOrderUpdate

    with pytest.raises(PydanticValidationError):
        TrackedOrderCreate(
            item_id="T4_RUNE",
            location_id="0007",
            auction_type="request",
            my_price=9_223_372_036_854_775_808,
        )
    with pytest.raises(PydanticValidationError):
        TrackedOrderCreate(
            item_id="T4_RUNE",
            location_id="0007",
            auction_type="request",
            my_price=100,
            my_amount=2_147_483_648,
        )
    with pytest.raises(PydanticValidationError):
        TrackedOrderUpdate(my_order_id=9_223_372_036_854_775_808)
