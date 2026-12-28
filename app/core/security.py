"""Cryptographic primitives for Stage 7.3 Web UI Auth.

This is the ONLY module in ``app/`` permitted to import ``jwt`` (PyJWT),
enforced by ``tests/unit/test_architecture_layers.py``.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import jwt

from app.core.exceptions import UnauthorizedError, ValidationError

_SCRYPT_N = 16_384
_SCRYPT_R = 8
_SCRYPT_P = 1
_SCRYPT_DKLEN = 32
_SCRYPT_MAXMEM = 32 * 1024 * 1024
_MIN_PASSWORD_LEN = 8
_MAX_PASSWORD_BYTES = 128


@dataclass(frozen=True, slots=True)
class AccessTokenClaims:
    """Validated claims extracted from a signed HS256 access JWT."""

    user_id: uuid.UUID
    username: str
    role: str
    jti: str
    expires_at: datetime
    token_version: int = 1


def hash_password(password: str) -> str:
    """Hash a plaintext password using ``hashlib.scrypt`` with a 128-bit random salt."""
    if len(password) < _MIN_PASSWORD_LEN:
        raise ValidationError(f"Password must be at least {_MIN_PASSWORD_LEN} characters long.")
    encoded = password.encode("utf-8")
    if len(encoded) > _MAX_PASSWORD_BYTES:
        raise ValidationError(f"Password must be at most {_MAX_PASSWORD_BYTES} UTF-8 bytes.")
    salt = secrets.token_bytes(16)
    dk = hashlib.scrypt(
        encoded,
        salt=salt,
        n=_SCRYPT_N,
        r=_SCRYPT_R,
        p=_SCRYPT_P,
        maxmem=_SCRYPT_MAXMEM,
        dklen=_SCRYPT_DKLEN,
    )
    return f"scrypt$n={_SCRYPT_N},r={_SCRYPT_R},p={_SCRYPT_P}${salt.hex()}${dk.hex()}"


def verify_password(password: str, stored_hash: str) -> bool:
    """Verify ``password`` against a stored ``scrypt`` hash in constant time."""
    if not password or not stored_hash:
        return False
    encoded = password.encode("utf-8")
    if len(encoded) > _MAX_PASSWORD_BYTES:
        return False
    parts = stored_hash.split("$")
    if len(parts) != 4 or parts[0] != "scrypt":
        return False
    try:
        param_map: dict[str, int] = {}
        for item in parts[1].split(","):
            key, val = item.split("=", 1)
            param_map[key] = int(val)
        n = param_map["n"]
        r = param_map["r"]
        p = param_map["p"]
        if n < 1024 or n > 65_536 or r < 1 or r > 16 or p < 1 or p > 4:
            return False
        salt = bytes.fromhex(parts[2])
        expected = bytes.fromhex(parts[3])
        if len(salt) < 8 or len(expected) < 16:
            return False
        derived = hashlib.scrypt(
            encoded,
            salt=salt,
            n=n,
            r=r,
            p=p,
            maxmem=_SCRYPT_MAXMEM,
            dklen=len(expected),
        )
    except (ValueError, KeyError, OverflowError):
        return False
    return hmac.compare_digest(derived, expected)


# Static precomputed-format dummy hash (0ms/0B at import; still runs full scrypt in verify_password).
_DUMMY_SCRYPT_HASH = (
    "scrypt$n=16384,r=8,p=1$0102030405060708090a0b0c0d0e0f10$"
    "0000000000000000000000000000000000000000000000000000000000000000"
)


def verify_dummy_password(password: str) -> None:
    """Run one constant-cost scrypt derivation to mitigate username enumeration timing."""
    verify_password(password, _DUMMY_SCRYPT_HASH)


def create_access_token(
    *,
    user_id: uuid.UUID,
    username: str,
    role: str,
    secret_key: str,
    expire_minutes: int,
    token_version: int = 1,
    now: datetime | None = None,
) -> str:
    """Issue a signed HS256 access JWT with ``sub``, ``username``, ``role``, ``typ``, ``jti``, ``tv``."""
    ts = now or datetime.now(UTC)
    exp = ts + timedelta(minutes=expire_minutes)
    payload = {
        "sub": str(user_id),
        "username": username,
        "role": role,
        "typ": "access",
        "jti": str(uuid.uuid4()),
        "tv": int(token_version),
        "iat": int(ts.timestamp()),
        "exp": int(exp.timestamp()),
    }
    return str(jwt.encode(payload, secret_key, algorithm="HS256"))


def decode_access_token(
    token: str,
    *,
    secret_key: str,
    now: datetime | None = None,
) -> AccessTokenClaims:
    """Validate signature, expiration, and claims of an HS256 access JWT."""
    if not token or not token.strip():
        raise UnauthorizedError("Missing access token.")
    try:
        decoded = jwt.decode(
            token,
            secret_key,
            algorithms=["HS256"],
            options={
                "verify_exp": now is None,
                "verify_iat": now is None,
                "require": ["sub", "exp", "iat", "typ", "username", "role", "jti", "tv"],
            },
        )
    except jwt.ExpiredSignatureError as exc:
        raise UnauthorizedError("Access token expired.") from exc
    except jwt.PyJWTError as exc:
        raise UnauthorizedError("Invalid access token.") from exc

    if decoded.get("typ") != "access":
        raise UnauthorizedError("Invalid token type.")

    try:
        user_id = uuid.UUID(str(decoded["sub"]))
        iat_ts = int(decoded["iat"])
        exp_ts = int(decoded["exp"])
        issued_at = datetime.fromtimestamp(iat_ts, tz=UTC)
        expires_at = datetime.fromtimestamp(exp_ts, tz=UTC)
    except (ValueError, TypeError, KeyError, OverflowError, OSError) as exc:
        raise UnauthorizedError("Malformed access token claims.") from exc
    if now is not None:
        if issued_at > now:
            raise UnauthorizedError("Access token is not yet valid.")
        if expires_at <= now:
            raise UnauthorizedError("Access token expired.")

    username = str(decoded.get("username") or "").strip()
    role = str(decoded.get("role") or "").strip()
    jti = str(decoded.get("jti") or "").strip()
    raw_tv = decoded.get("tv")
    if isinstance(raw_tv, bool) or not isinstance(raw_tv, int) or raw_tv < 1:
        raise UnauthorizedError("Malformed access token claims.")
    if not username or not role or not jti:
        raise UnauthorizedError("Malformed access token claims.")

    return AccessTokenClaims(
        user_id=user_id,
        username=username,
        role=role,
        jti=jti,
        expires_at=expires_at,
        token_version=raw_tv,
    )


def generate_refresh_token() -> str:
    """Generate a high-entropy opaque refresh token (384 bits)."""
    return secrets.token_urlsafe(48)


def hash_refresh_token(raw_token: str) -> str:
    """Compute SHA-256 hex digest of a raw refresh token for database storage."""
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def generate_csrf_token() -> str:
    """Generate a high-entropy double-submit CSRF token (256 bits)."""
    return secrets.token_urlsafe(32)


def verify_csrf_tokens(cookie_token: str | None, header_token: str | None) -> bool:
    """Compare double-submit CSRF cookie and header tokens in constant time."""
    if not cookie_token or not header_token:
        return False
    return hmac.compare_digest(cookie_token.encode("utf-8"), header_token.encode("utf-8"))
