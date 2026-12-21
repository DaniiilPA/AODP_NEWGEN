import json
from collections.abc import Awaitable, Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from scripts.probe_aodp import (
    build_http_probe_app,
    decode_json_payload,
    probe_nats,
    resolve_nats_url,
    save_fixture,
    summarize_market_order,
)


@pytest.mark.parametrize(
    ("server", "expected_port"),
    [
        ("europe", "34222"),
        ("west", "4222"),
        ("east", "24222"),
        ("EUROPE", "34222"),
    ],
)
def test_resolve_nats_url_by_server(server: str, expected_port: str) -> None:
    expected = f"nats://public:thenewalbiondata@nats.albion-online-data.com:{expected_port}"
    assert resolve_nats_url(server=server) == expected


def test_resolve_nats_url_explicit_override_and_invalid_server() -> None:
    custom = "nats://custom:pass@127.0.0.1:4222"
    assert resolve_nats_url(server="europe", explicit_url=custom) == custom

    with pytest.raises(ValueError, match="Unsupported Albion server"):
        resolve_nats_url(server="mars")


def test_decode_json_payload_valid_and_malformed() -> None:
    assert decode_json_payload(b'{"Orders": [1, 2]}') == {"Orders": [1, 2]}
    assert decode_json_payload(b"[1, 2, 3]") == [1, 2, 3]
    assert decode_json_payload(b"{broken json") is None
    assert decode_json_payload(b"\xff\xfe\xfd") is None


def test_save_fixture_writes_utf8_json(tmp_path: Path) -> None:
    payload = {"ItemTypeId": "T5_RELIC", "LocationId": "0007", "Name": "Реликвия"}
    saved = save_fixture(tmp_path / "nested", "sample.json", payload)

    assert saved == tmp_path / "nested" / "sample.json"
    assert json.loads(saved.read_text(encoding="utf-8")) == payload


def test_summarize_market_order_preserves_leading_zeros() -> None:
    order = {
        "Id": 123456,
        "ItemTypeId": "T5_RELIC",
        "LocationId": "0007",
        "QualityLevel": 1,
        "EnchantmentLevel": 0,
        "UnitPriceSilver": 11300000,
        "Amount": 18,
        "AuctionType": "offer",
        "Expires": "2026-12-31T01:29:20",
    }
    summary = summarize_market_order(order)
    assert summary["LocationId"] == "0007"
    assert summary["LocationIdType"] == "str"
    assert summary["UnitPriceSilver"] == 11300000
    assert summary["AuctionType"] == "offer"

    int_order = {**order, "LocationId": 2004, "UnitPriceSilver": 111}
    int_summary = summarize_market_order(int_order)
    assert int_summary["LocationId"] == 2004
    assert int_summary["LocationIdType"] == "int"
    assert int_summary["UnitPriceSilver"] == 111


@pytest.mark.asyncio
async def test_http_probe_app_valid_and_error_cases(tmp_path: Path) -> None:
    secret = "local-probe-secret-1234"
    app = build_http_probe_app(secret=secret, output_dir=tmp_path, max_body_bytes=256)
    transport = httpx.ASGITransport(app=app)

    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        valid_payload = {"Orders": [{"Id": 1, "LocationId": "0007", "UnitPriceSilver": 50000}]}
        resp = await client.post(f"/{secret}/marketorders.ingest", json=valid_payload)
        assert resp.status_code == 200
        assert resp.json() == {
            "status": "ok",
            "endpoint": "marketorders.ingest",
            "saved": "http_marketorders_ingest.json",
        }
        saved_file = tmp_path / "http_marketorders_ingest.json"
        assert json.loads(saved_file.read_text(encoding="utf-8")) == valid_payload

        bad_secret = await client.post("/wrong-secret/marketorders.ingest", json=valid_payload)
        assert bad_secret.status_code == 403
        assert len(list(tmp_path.iterdir())) == 1

        # Non-ASCII URL secret must fail closed with 403 instead of raising TypeError (500).
        non_ascii_secret = await client.post("/секрет/marketorders.ingest", json=valid_payload)
        assert non_ascii_secret.status_code == 403

        unknown_ep = await client.post(f"/{secret}/unknown.ingest", json=valid_payload)
        assert unknown_ep.status_code == 404

        too_large = await client.post(
            f"/{secret}/marketorders.ingest",
            content=b'{"x":"' + (b"a" * 300) + b'"}',
            headers={"content-type": "application/json"},
        )
        assert too_large.status_code == 413

        oversized_header = await client.post(
            f"/{secret}/marketorders.ingest",
            content=b"{}",
            headers={"content-type": "application/json", "content-length": "999"},
        )
        assert oversized_header.status_code == 413

        non_numeric_header = await client.post(
            f"/{secret}/marketorders.ingest",
            content=b"{}",
            headers={"content-type": "application/json", "content-length": "abc"},
        )
        assert non_numeric_header.status_code == 400

        negative_header = await client.post(
            f"/{secret}/marketorders.ingest",
            content=b"{}",
            headers={"content-type": "application/json", "content-length": "-5"},
        )
        assert negative_header.status_code == 400

        bad_json = await client.post(
            f"/{secret}/marketorders.ingest",
            content=b"{not-json",
            headers={"content-type": "application/json"},
        )
        assert bad_json.status_code == 400


@pytest.mark.asyncio
async def test_probe_nats_skips_malformed_caps_quota_and_saves_fixture(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import nats

    callbacks: dict[str, Callable[[Any], Awaitable[None]]] = {}

    class FakeNatsClient:
        def __init__(self) -> None:
            self.is_connected = True
            self.drained = False

        async def subscribe(self, subject: str, cb: Callable[[Any], Awaitable[None]]) -> None:
            callbacks[subject] = cb
            if subject == "marketorders.deduped":
                await cb(SimpleNamespace(data=b"{bad-json"))
                await cb(SimpleNamespace(data=b'{"Id": 1, "LocationId": 2004, "UnitPriceSilver": 111}'))
                await cb(SimpleNamespace(data=b'{"Id": 2, "LocationId": 2004, "UnitPriceSilver": 100}'))
                await cb(SimpleNamespace(data=b'{"Id": 3, "LocationId": 2004, "UnitPriceSilver": 90}'))

        async def drain(self) -> None:
            self.drained = True

        async def close(self) -> None:
            self.is_connected = False

    fake_nc = FakeNatsClient()

    async def fake_connect(**_kwargs: Any) -> FakeNatsClient:
        return fake_nc

    monkeypatch.setattr(nats, "connect", fake_connect)

    result = await probe_nats(
        url="nats://fake:4222",
        subjects=("marketorders.deduped",),
        samples_per_subject=2,
        timeout_seconds=2.0,
        output_dir=tmp_path,
    )

    assert len(result["marketorders.deduped"]) == 2
    assert [item["Id"] for item in result["marketorders.deduped"]] == [1, 2]
    assert fake_nc.drained is True
    saved_file = tmp_path / "nats_marketorders_deduped.json"
    assert saved_file.exists()
    assert json.loads(saved_file.read_text(encoding="utf-8")) == result["marketorders.deduped"]


@pytest.mark.asyncio
async def test_probe_nats_handles_timeout_without_creating_empty_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import nats

    class SilentNatsClient:
        def __init__(self) -> None:
            self.is_connected = True
            self.drained = False

        async def subscribe(self, subject: str, cb: Callable[[Any], Awaitable[None]]) -> None:
            return None

        async def drain(self) -> None:
            self.drained = True

        async def close(self) -> None:
            self.is_connected = False

    fake_nc = SilentNatsClient()

    async def fake_connect(**_kwargs: Any) -> SilentNatsClient:
        return fake_nc

    monkeypatch.setattr(nats, "connect", fake_connect)

    result = await probe_nats(
        url="nats://fake:4222",
        subjects=("goldprices.deduped",),
        samples_per_subject=1,
        timeout_seconds=0.05,
        output_dir=tmp_path,
    )

    assert result == {"goldprices.deduped": []}
    assert fake_nc.drained is True
    assert list(tmp_path.iterdir()) == []
