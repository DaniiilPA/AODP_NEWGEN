import httpx
import pytest
from pydantic import ValidationError as PydanticValidationError

from app.core.config import Settings
from app.core.exceptions import UpstreamServiceError
from app.infra.aodp_rest_client import (
    AODP_CITY_NAME_TO_ID,
    MAX_AODP_URL_LENGTH,
    AodpPartialFetchError,
    AodpRestClient,
    _parse_aodp_datetime,
    chunk_aodp_price_urls,
)
from app.infra.dumps_fetcher import DumpsFetcher


def test_chunk_aodp_price_urls_enforces_2500_char_limit_and_preserves_all_items() -> None:
    items = [f"T6_CAPEITEM_FW_FORTSTERLING_ITEM_{i:03d}@3" for i in range(180)]
    urls = chunk_aodp_price_urls(
        "https://europe.albion-online-data.com",
        items,
        location_ids=("0007", "1002", "2004", "3008", "4002"),
        qualities=(1,),
        max_url_length=MAX_AODP_URL_LENGTH,
    )
    assert len(urls) >= 3
    for url in urls:
        assert len(url) <= MAX_AODP_URL_LENGTH
        assert "Thetford" in url
        assert "Fort%20Sterling" in url

    # Every unique item appears in at least one URL
    joined = " ".join(urls)
    for item_id in items:
        assert item_id in joined

    assert AODP_CITY_NAME_TO_ID["thetford"] == "0007"
    assert AODP_CITY_NAME_TO_ID["black market"] == "3003"
    assert _parse_aodp_datetime("0001-01-01T00:00:00") is None
    assert _parse_aodp_datetime("9999-12-31T23:59:59-14:00") is None
    assert _parse_aodp_datetime("2026-12-28T10:00:00Z") is not None


def test_settings_aodp_rest_url_and_bm_freshness_validation() -> None:
    s_eu = Settings(_env_file=None, INGEST_SECRET="a" * 32, ALBION_SERVER="europe")  # type: ignore[call-arg]
    assert s_eu.resolved_aodp_rest_url() == "https://europe.albion-online-data.com"

    s_west = Settings(_env_file=None, INGEST_SECRET="a" * 32, ALBION_SERVER="west")  # type: ignore[call-arg]
    assert s_west.resolved_aodp_rest_url() == "https://west.albion-online-data.com"

    s_custom = Settings(  # type: ignore[call-arg]
        _env_file=None,
        INGEST_SECRET="a" * 32,
        AODP_REST_BASE_URL="https://custom.example.com/",
    )
    assert s_custom.resolved_aodp_rest_url() == "https://custom.example.com"

    with pytest.raises(PydanticValidationError):
        Settings(  # type: ignore[call-arg]
            _env_file=None,
            INGEST_SECRET="a" * 32,
            MATH_BM_FRESH_MINUTES=30,
            MATH_BM_WARN_MINUTES=15,
        )


async def test_aodp_rest_client_handles_valid_malformed_oversized_and_http_errors() -> None:
    payload = [
        {
            "item_id": "T5_CAPE",
            "city": "Thetford",
            "quality": 1,
            "sell_price_min": 14_000,
            "sell_price_min_date": "2026-12-28T10:00:00",
            "buy_price_max": 10_000,
            "buy_price_max_date": "2026-12-28T10:05:00",
        },
        # Oversized price (> INT64_MAX) becomes None rather than crashing BIGINT upsert
        {
            "item_id": "T5_RUNE",
            "city": "Lymhurst",
            "quality": 1,
            "sell_price_min": 10**25,
            "buy_price_max": 500,
            "buy_price_max_date": "2026-12-28T10:05:00",
        },
        # Malformed types / oversized item_id skipped cleanly
        {"item_id": 12345, "city": "Thetford", "quality": 1, "buy_price_max": 100},
        {"item_id": "X" * 129, "city": "Thetford", "quality": 1, "buy_price_max": 100},
    ]

    ok_client = AodpRestClient(
        base_url="https://europe.albion-online-data.com",
        transport=httpx.MockTransport(lambda _req: httpx.Response(200, json=payload)),
    )
    entries = await ok_client.fetch_prices(["T5_CAPE", "T5_RUNE"], location_ids=("0007", "1002"))
    assert len(entries) == 2
    by_id = {e.item_id: e for e in entries}
    assert by_id["T5_CAPE"].location_id == "0007"
    assert by_id["T5_CAPE"].buy_price_max == 10_000
    assert by_id["T5_RUNE"].sell_price_min is None
    assert by_id["T5_RUNE"].buy_price_max == 500

    # HTTP 429 -> UpstreamServiceError(503)
    rate_limited = AodpRestClient(
        base_url="https://europe.albion-online-data.com",
        transport=httpx.MockTransport(lambda _req: httpx.Response(429, text="Too Many Requests")),
    )
    with pytest.raises(UpstreamServiceError) as exc_429:
        await rate_limited.fetch_prices(["T5_CAPE"], location_ids=("0007",))
    assert exc_429.value.status_code == 503

    # Non-JSON Cloudflare HTML error page -> UpstreamServiceError(502)
    bad_json = AodpRestClient(
        base_url="https://europe.albion-online-data.com",
        transport=httpx.MockTransport(lambda _req: httpx.Response(200, text="<html>Cloudflare</html>")),
    )
    with pytest.raises(UpstreamServiceError) as exc_json:
        await bad_json.fetch_prices(["T5_CAPE"], location_ids=("0007",))
    assert exc_json.value.status_code == 502

    # Oversized body (via Content-Length header or streamed chunks) -> UpstreamServiceError(502)
    oversized_cl = AodpRestClient(
        base_url="https://europe.albion-online-data.com",
        max_response_bytes=64,
        transport=httpx.MockTransport(
            lambda _req: httpx.Response(200, content=b"[" + b" " * 128 + b"]", headers={"Content-Length": "130"})
        ),
    )
    with pytest.raises(UpstreamServiceError) as exc_cl:
        await oversized_cl.fetch_prices(["T5_CAPE"], location_ids=("0007",))
    assert exc_cl.value.status_code == 502

    class _ChunkedStream(httpx.AsyncByteStream):
        async def __aiter__(self):  # type: ignore[no-untyped-def]
            yield b"[" + b"x" * 50
            yield b"y" * 50 + b"]"

    oversized_stream = AodpRestClient(
        base_url="https://europe.albion-online-data.com",
        max_response_bytes=64,
        transport=httpx.MockTransport(lambda _req: httpx.Response(200, stream=_ChunkedStream())),
    )
    with pytest.raises(UpstreamServiceError) as exc_stream:
        await oversized_stream.fetch_prices(["T5_CAPE"], location_ids=("0007",))
    assert exc_stream.value.status_code == 502

    # Total wall-clock budget exceeded -> UpstreamServiceError(504)
    expired_budget = AodpRestClient(
        base_url="https://europe.albion-online-data.com",
        max_total_seconds=0.0,
        transport=httpx.MockTransport(lambda _req: httpx.Response(200, json=[])),
    )
    with pytest.raises(UpstreamServiceError) as exc_budget:
        await expired_budget.fetch_prices(["T5_CAPE"], location_ids=("0007",))
    assert exc_budget.value.status_code == 504


def test_aodp_cooldown_tracker_inflight_dedup_and_release() -> None:
    from datetime import UTC, datetime, timedelta

    from app.services.math_service import AodpCooldownTracker

    now = datetime(2026, 12, 28, 12, 0, tzinfo=UTC)
    tracker = AodpCooldownTracker()

    claimed, skipped = tracker.claim_inflight(
        ["T5_CAPE", "T6_CAPE"],
        db_last_fetches={},
        now=now,
        cooldown_seconds=300,
    )
    assert claimed == ["T5_CAPE", "T6_CAPE"]
    assert skipped == 0
    assert tracker.is_inflight("T5_CAPE", now=now) is True

    # Concurrent caller skips already in-flight items (even with force=True)
    claimed2, skipped2 = tracker.claim_inflight(
        ["T5_CAPE", "T7_CAPE"],
        db_last_fetches={},
        now=now + timedelta(seconds=1),
        cooldown_seconds=300,
        force=True,
    )
    assert claimed2 == ["T7_CAPE"]
    assert skipped2 == 1

    # Releasing without marking allows retry
    tracker.release_inflight(["T5_CAPE", "T6_CAPE", "T7_CAPE"])
    assert tracker.is_inflight("T5_CAPE", now=now) is False
    claimed3, skipped3 = tracker.claim_inflight(
        ["T5_CAPE"],
        db_last_fetches={},
        now=now + timedelta(seconds=2),
        cooldown_seconds=300,
    )
    assert claimed3 == ["T5_CAPE"]
    assert skipped3 == 0


async def test_aodp_rest_client_partial_chunk_failure_preserves_earlier_chunks() -> None:
    call_idx = 0

    def _handler(_req: httpx.Request) -> httpx.Response:
        nonlocal call_idx
        call_idx += 1
        if call_idx == 1:
            return httpx.Response(
                200,
                json=[
                    {
                        "item_id": "T5_CAPE_ITEM_AAA",
                        "city": "Thetford",
                        "quality": 1,
                        "buy_price_max": 12_000,
                        "buy_price_max_date": "2026-12-28T10:00:00",
                    }
                ],
            )
        return httpx.Response(429, text="rate limited")

    client = AodpRestClient(
        base_url="https://europe.albion-online-data.com",
        max_url_length=115,
        transport=httpx.MockTransport(_handler),
    )
    with pytest.raises(AodpPartialFetchError) as exc_info:
        await client.fetch_prices(
            ["T5_CAPE_ITEM_AAA", "T6_CAPE_ITEM_BBB"],
            location_ids=("0007",),
        )
    err = exc_info.value
    assert err.status_code == 503
    assert err.failed_chunk_index == 1
    assert err.total_chunks == 2
    assert err.succeeded_item_ids == ["T5_CAPE_ITEM_AAA"]
    assert len(err.entries) == 1
    assert err.entries[0].buy_price_max == 12_000


async def test_dumps_fetcher_streams_items_json_and_strips_unused_locales() -> None:
    raw_items = [
        {
            "Index": "101",
            "UniqueName": "T6_ARMOR_PLATE_HELL",
            "LocalizationNameVariable": "@ITEMS_T6_ARMOR_PLATE_HELL",
            "LocalizedNames": {
                "EN-US": "Master's Demon Armor",
                "RU-RU": "Демоническая броня",
                "DE-DE": "Dämonenrüstung",
                "FR-FR": "Armure démoniaque",
            },
            "LocalizedDescriptions": {
                "EN-US": "Long description text to drop",
                "RU-RU": "Длинное описание",
            },
        }
    ]
    fetcher = DumpsFetcher(
        items_url="https://dumps.example/items.json",
        transport=httpx.MockTransport(lambda _req: httpx.Response(200, json=raw_items)),
    )
    parsed = await fetcher.fetch_items_json()
    assert len(parsed) == 1
    assert set(parsed[0].keys()) == {"UniqueName", "Index", "LocalizedNames"}
    assert "LocalizedDescriptions" not in parsed[0]
    assert parsed[0]["LocalizedNames"] == {
        "EN-US": "Master's Demon Armor",
        "RU-RU": "Демоническая броня",
    }
