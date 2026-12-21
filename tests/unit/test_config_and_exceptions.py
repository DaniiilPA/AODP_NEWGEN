import pytest
from pydantic import ValidationError as PydanticValidationError

from app.core.config import Settings
from app.core.exceptions import AppException, ConflictError, NotFoundError, UnauthorizedIngestError, ValidationError


@pytest.mark.parametrize(
    ("server", "expected_port"),
    [
        ("europe", "34222"),
        ("west", "4222"),
        ("east", "24222"),
    ],
)
def test_resolved_aodp_nats_url_by_region(server: str, expected_port: str) -> None:
    cfg = Settings(
        ALBION_SERVER=server,  # type: ignore[arg-type]
        AODP_NATS_URL="",
        INGEST_SECRET="test-secret-value-at-least-16-chars",
    )
    assert cfg.resolved_aodp_nats_url() == f"nats://public:thenewalbiondata@nats.albion-online-data.com:{expected_port}"


def test_resolved_aodp_nats_url_explicit_override() -> None:
    custom = "nats://custom:secret@127.0.0.1:4222"
    cfg = Settings(
        ALBION_SERVER="europe",
        AODP_NATS_URL=custom,
        INGEST_SECRET="test-secret-value-at-least-16-chars",
    )
    assert cfg.resolved_aodp_nats_url() == custom


def test_settings_defaults_and_secret_min_length() -> None:
    cfg = Settings(INGEST_SECRET="test-secret-value-at-least-16-chars")
    assert cfg.ALBION_SERVER == "europe"
    assert cfg.ORDER_TTL_HOURS == 48
    assert cfg.INGEST_MAX_BODY_BYTES == 5 * 1024 * 1024

    with pytest.raises(PydanticValidationError):
        Settings(INGEST_SECRET="too-short")


def test_app_exception_overrides() -> None:
    err = AppException("boom", code="CUSTOM_CODE", status_code=418)
    assert err.message == "boom"
    assert err.code == "CUSTOM_CODE"
    assert err.status_code == 418
    assert str(err) == "boom"

    assert ValidationError("bad").status_code == 422
    assert UnauthorizedIngestError("nope").status_code == 403
    assert NotFoundError("missing").status_code == 404
    assert ConflictError("dup").status_code == 409
