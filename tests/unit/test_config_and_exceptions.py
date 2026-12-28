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
        _env_file=None,  # type: ignore[call-arg]
        ALBION_SERVER=server,  # type: ignore[arg-type]
        AODP_NATS_URL="",
        INGEST_SECRET="test-secret-value-at-least-16-chars",
    )
    assert cfg.resolved_aodp_nats_url() == f"nats://public:thenewalbiondata@nats.albion-online-data.com:{expected_port}"


def test_resolved_aodp_nats_url_explicit_override() -> None:
    custom = "nats://custom:secret@127.0.0.1:4222"
    cfg = Settings(
        _env_file=None,  # type: ignore[call-arg]
        ALBION_SERVER="europe",
        AODP_NATS_URL=custom,
        INGEST_SECRET="test-secret-value-at-least-16-chars",
    )
    assert cfg.resolved_aodp_nats_url() == custom


def test_settings_defaults_and_secret_min_length() -> None:
    cfg = Settings(
        _env_file=None,  # type: ignore[call-arg]
        INGEST_SECRET="test-secret-value-at-least-16-chars",
    )
    assert cfg.ALBION_SERVER == "europe"
    assert cfg.ORDER_TTL_HOURS == 24
    assert cfg.INGEST_MAX_BODY_BYTES == 5 * 1024 * 1024

    assert cfg.ENV == "dev"
    assert cfg.HISTORY_TTL_DAYS_INTRADAY == 3
    assert cfg.HISTORY_TTL_DAYS_DAILY == 14
    assert cfg.GOLD_TTL_DAYS == 30
    assert cfg.DONE_ORDER_TTL_DAYS == 14
    assert "192.168.0.0/16" in cfg.TRUSTED_PROXY_IPS

    with pytest.raises(PydanticValidationError):
        Settings(_env_file=None, INGEST_SECRET="too-short")  # type: ignore[call-arg]


def test_ingest_secrets_and_telegram_chat_ids_parsing() -> None:
    fallback = Settings(
        _env_file=None,  # type: ignore[call-arg]
        INGEST_SECRET="fallback-secret-at-least-16-chars",
        TELEGRAM_ALLOWED_CHAT_ID=111,
    )
    assert fallback.resolved_ingest_secrets() == {"default": "fallback-secret-at-least-16-chars"}
    assert fallback.resolved_telegram_chat_ids() == [111]

    empty_chat = Settings(
        _env_file=None,  # type: ignore[call-arg]
        INGEST_SECRET="fallback-secret-at-least-16-chars",
        TELEGRAM_ALLOWED_CHAT_ID="",  # type: ignore[arg-type]
        TELEGRAM_ALLOWED_CHAT_IDS="222",
    )
    assert empty_chat.TELEGRAM_ALLOWED_CHAT_ID is None
    assert empty_chat.resolved_telegram_chat_ids() == [222]

    multi = Settings(
        _env_file=None,  # type: ignore[call-arg]
        INGEST_SECRET="fallback-secret-at-least-16-chars",
        INGEST_SECRETS="pc1:secret-one-at-least-16-chars, pc2:secret-two-at-least-16-chars",
        TELEGRAM_ALLOWED_CHAT_ID=111,
        TELEGRAM_ALLOWED_CHAT_IDS="111, 222, -100333",
    )
    assert multi.resolved_ingest_secrets() == {
        "pc1": "secret-one-at-least-16-chars",
        "pc2": "secret-two-at-least-16-chars",
    }
    assert multi.resolved_telegram_chat_ids() == [111, 222, -100333]

    bare = Settings(
        _env_file=None,  # type: ignore[call-arg]
        INGEST_SECRET="fallback-secret-at-least-16-chars",
        INGEST_SECRETS="bare-secret-one-16chars, bare-secret-two-16chars",
    )
    assert bare.resolved_ingest_secrets() == {
        "client_1": "bare-secret-one-16chars",
        "client_2": "bare-secret-two-16chars",
    }

    with pytest.raises(PydanticValidationError):
        Settings(
            _env_file=None,  # type: ignore[call-arg]
            INGEST_SECRET="fallback-secret-at-least-16-chars",
            INGEST_SECRETS="pc1:short",
        )
    with pytest.raises(PydanticValidationError):
        Settings(
            _env_file=None,  # type: ignore[call-arg]
            INGEST_SECRET="fallback-secret-at-least-16-chars",
            INGEST_SECRETS="pc1:secret-one-at-least-16-chars,pc1:secret-two-at-least-16-chars",
        )
    with pytest.raises(PydanticValidationError):
        Settings(
            _env_file=None,  # type: ignore[call-arg]
            INGEST_SECRET="fallback-secret-at-least-16-chars",
            INGEST_SECRETS=":secret-one-at-least-16-chars",
        )
    with pytest.raises(PydanticValidationError):
        Settings(
            _env_file=None,  # type: ignore[call-arg]
            INGEST_SECRET="fallback-secret-at-least-16-chars",
            TELEGRAM_ALLOWED_CHAT_IDS="123,notanint",
        )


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
