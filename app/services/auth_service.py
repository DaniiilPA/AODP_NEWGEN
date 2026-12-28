"""Authentication use-cases: login rate-limiting, refresh rotation, family revocation, logout."""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections import deque
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TypeVar

from app.core.config import settings
from app.core.exceptions import RateLimitError, UnauthorizedError
from app.core.security import (
    create_access_token,
    decode_access_token,
    generate_csrf_token,
    generate_refresh_token,
    hash_refresh_token,
    verify_dummy_password,
    verify_password,
)
from app.db.models.auth import User
from app.repositories.auth_repo import AuthRepository, normalize_username

logger = logging.getLogger(__name__)

_RATE_LIMIT_MAX_KEYS_PER_MAP = 1024
_DEFAULT_GLOBAL_USER_MIN_ATTEMPTS = 30
# Bound concurrent scrypt derivations (~16 MiB peak on 1 GB VPS) off the event loop.
_SCRYPT_SEMAPHORE = asyncio.Semaphore(1)
_K = TypeVar("_K", str, tuple[str, str])


class LoginRateLimiter:
    """Bounded in-memory sliding-window rate limiter protecting against brute-force and remote DoS.

    Applies strict ``max_attempts`` per ``(client_ip, username)`` pair and per ``client_ip``,
    plus a higher global per-username circuit breaker (``>= 30``) so an attacker from a single
    external IP cannot lock out a teammate's account from another IP.
    """

    def __init__(
        self,
        *,
        max_attempts: int | None = None,
        window_seconds: int | None = None,
        global_user_max_attempts: int | None = None,
        max_keys: int = _RATE_LIMIT_MAX_KEYS_PER_MAP,
    ) -> None:
        self._max_attempts = max_attempts
        self._window_seconds = window_seconds
        self._global_user_max_attempts = global_user_max_attempts
        self._max_keys = max_keys
        self._ip_buckets: dict[str, deque[datetime]] = {}
        self._ip_user_buckets: dict[tuple[str, str], deque[datetime]] = {}
        self._user_global_buckets: dict[str, deque[datetime]] = {}

    def _effective_limits(self) -> tuple[int, int, int]:
        max_att = self._max_attempts if self._max_attempts is not None else settings.AUTH_LOGIN_MAX_ATTEMPTS
        win_sec = self._window_seconds if self._window_seconds is not None else settings.AUTH_LOGIN_WINDOW_SECONDS
        global_user_max = (
            self._global_user_max_attempts
            if self._global_user_max_attempts is not None
            else max(_DEFAULT_GLOBAL_USER_MIN_ATTEMPTS, max_att * 6)
        )
        return max_att, win_sec, global_user_max

    @staticmethod
    def _prune_bucket(buckets: dict[_K, deque[datetime]], key: _K, cutoff: datetime) -> deque[datetime]:
        dq = buckets.get(key)
        if dq is None:
            return deque()
        while dq and dq[0] <= cutoff:
            dq.popleft()
        if not dq:
            buckets.pop(key, None)
        return dq

    def _evict_if_full(self, buckets: dict[_K, deque[datetime]], *, cutoff: datetime, limit: int) -> None:
        if len(buckets) <= self._max_keys:
            return
        # First prune all expired buckets across the map.
        expired_keys = [k for k, dq in buckets.items() if not dq or dq[-1] <= cutoff]
        for k in expired_keys:
            buckets.pop(k, None)
        if len(buckets) <= self._max_keys:
            return
        # Prefer evicting oldest non-limited buckets so junk floods cannot clear active lockouts.
        non_limited = [k for k, dq in buckets.items() if len(dq) < limit]
        candidates = non_limited if non_limited else list(buckets.keys())
        victim = min(candidates, key=lambda k: buckets[k][-1])
        buckets.pop(victim, None)

    def check_and_consume(self, *, client_ip: str, username: str, now: datetime) -> bool:
        """Atomically check and consume one login attempt across IP, ``(IP, user)``, and global user buckets.

        Returns ``True`` if allowed, or ``False`` if any bucket is currently rate-limited.
        """
        max_att, win_sec, global_user_max = self._effective_limits()
        cutoff = now - timedelta(seconds=win_sec)
        pair = (client_ip, username)
        ip_dq = self._prune_bucket(self._ip_buckets, client_ip, cutoff)
        pair_dq = self._prune_bucket(self._ip_user_buckets, pair, cutoff)
        global_user_dq = self._prune_bucket(self._user_global_buckets, username, cutoff)
        if len(ip_dq) >= max_att or len(pair_dq) >= max_att or len(global_user_dq) >= global_user_max:
            return False

        ip_dq.append(now)
        self._ip_buckets[client_ip] = ip_dq
        self._evict_if_full(self._ip_buckets, cutoff=cutoff, limit=max_att)

        pair_dq.append(now)
        self._ip_user_buckets[pair] = pair_dq
        self._evict_if_full(self._ip_user_buckets, cutoff=cutoff, limit=max_att)

        global_user_dq.append(now)
        self._user_global_buckets[username] = global_user_dq
        self._evict_if_full(self._user_global_buckets, cutoff=cutoff, limit=global_user_max)
        return True

    def clear(self, *, client_ip: str, username: str) -> None:
        """Clear ``(client_ip, username)`` history on success without wiping unrelated failures."""
        self._ip_user_buckets.pop((client_ip, username), None)
        # Refund only the current successful attempt from shared IP / global-user buckets.
        for shared_map, key in ((self._ip_buckets, client_ip), (self._user_global_buckets, username)):
            dq = shared_map.get(key)
            if dq:
                dq.pop()
                if not dq:
                    shared_map.pop(key, None)


@dataclass(frozen=True, slots=True)
class IssuedSession:
    """Tokens and user returned on login or refresh rotation."""

    user: User
    access_token: str
    refresh_token: str
    csrf_token: str


@dataclass(frozen=True, slots=True)
class RefreshOutcome:
    """Explicit outcome allowing the API layer to commit family revocations before returning 401."""

    session: IssuedSession | None = None
    error_message: str | None = None
    requires_commit: bool = False


class AuthService:
    """Orchestrates user authentication, refresh rotation, reuse detection, and logout."""

    def __init__(
        self,
        *,
        repo: AuthRepository,
        rate_limiter: LoginRateLimiter | None = None,
        jwt_secret: str | None = None,
        access_expire_minutes: int | None = None,
        refresh_expire_days: int | None = None,
    ) -> None:
        self._repo = repo
        self._rate_limiter = rate_limiter or LoginRateLimiter()
        self._jwt_secret = jwt_secret
        self._access_expire_minutes = access_expire_minutes
        self._refresh_expire_days = refresh_expire_days

    def _secret(self) -> str:
        return self._jwt_secret if self._jwt_secret is not None else settings.JWT_SECRET_KEY

    def _access_minutes(self) -> int:
        return (
            self._access_expire_minutes
            if self._access_expire_minutes is not None
            else settings.ACCESS_TOKEN_EXPIRE_MINUTES
        )

    def _refresh_days(self) -> int:
        return (
            self._refresh_expire_days if self._refresh_expire_days is not None else settings.REFRESH_TOKEN_EXPIRE_DAYS
        )

    async def login(
        self,
        *,
        username: str,
        password: str,
        client_ip: str,
        user_agent: str | None = None,
        now: datetime | None = None,
    ) -> IssuedSession:
        """Authenticate a user with atomic rate limiting and bounded off-loop scrypt verification."""
        ts = now or datetime.now(UTC)
        norm_user = normalize_username(username)

        if not self._rate_limiter.check_and_consume(client_ip=client_ip, username=norm_user, now=ts):
            raise RateLimitError("Too many failed login attempts. Please try again later.")

        user = await self._repo.get_user_by_username(norm_user)
        user_id = user.id if user is not None else None
        password_hash = user.password_hash if user is not None else None
        # Release the read-only DB transaction/connection before waiting on scrypt semaphore.
        await self._repo.release_read_transaction()

        if user_id is None or password_hash is None:
            async with _SCRYPT_SEMAPHORE:
                await asyncio.to_thread(verify_dummy_password, password)
            raise UnauthorizedError("Invalid username or password.")

        async with _SCRYPT_SEMAPHORE:
            password_ok = await asyncio.to_thread(verify_password, password, password_hash)
        if not password_ok:
            raise UnauthorizedError("Invalid username or password.")

        # Re-read fresh user row (FOR SHARE) after scrypt to prevent TOCTOU races with
        # concurrent set-password, deactivate, deletion, or logout-all.
        fresh_user = await self._repo.get_user_by_id_fresh(user_id, for_share=True)
        if fresh_user is None or not fresh_user.is_active or fresh_user.password_hash != password_hash:
            raise UnauthorizedError("Invalid username or password.")

        self._rate_limiter.clear(client_ip=client_ip, username=norm_user)

        family_id = uuid.uuid4()
        raw_refresh = generate_refresh_token()
        refresh_hash = hash_refresh_token(raw_refresh)
        await self._repo.create_refresh_token(
            user_id=fresh_user.id,
            family_id=family_id,
            token_hash=refresh_hash,
            expires_at=ts + timedelta(days=self._refresh_days()),
            user_agent=user_agent,
        )
        access = create_access_token(
            user_id=fresh_user.id,
            username=fresh_user.username,
            role=fresh_user.role,
            secret_key=self._secret(),
            expire_minutes=self._access_minutes(),
            token_version=fresh_user.token_version,
            now=ts,
        )
        return IssuedSession(
            user=fresh_user,
            access_token=access,
            refresh_token=raw_refresh,
            csrf_token=generate_csrf_token(),
        )

    async def refresh(
        self,
        raw_refresh_token: str | None,
        *,
        user_agent: str | None = None,
        now: datetime | None = None,
    ) -> RefreshOutcome:
        """Rotate a refresh token; revoke entire ``family_id`` if a revoked token is reused."""
        if not raw_refresh_token or not raw_refresh_token.strip():
            return RefreshOutcome(error_message="Missing refresh token.")

        ts = now or datetime.now(UTC)
        token_hash = hash_refresh_token(raw_refresh_token)
        # Align lock ordering (users FOR SHARE -> refresh_tokens FOR UPDATE) with logout_all()/set-password
        # so a concurrent READ COMMITTED revocation can never miss a freshly rotated refresh token.
        token_user_id = await self._repo.get_refresh_token_user_id_by_hash(token_hash)
        if token_user_id is None:
            return RefreshOutcome(error_message="Invalid refresh token.")

        user = await self._repo.get_user_by_id_fresh(token_user_id, for_share=True)
        row = await self._repo.get_refresh_token_by_hash_for_update(token_hash)
        if row is None:
            return RefreshOutcome(error_message="Invalid refresh token.")

        if row.revoked_at is not None:
            revoked_count = await self._repo.revoke_family(row.family_id, revoked_at=ts)
            logger.warning(
                "Refresh token reuse detected for user_id=%s family_id=%s; revoked %d active tokens in family.",
                row.user_id,
                row.family_id,
                revoked_count,
            )
            return RefreshOutcome(
                error_message="Refresh token reuse detected; session family revoked.",
                requires_commit=True,
            )

        if row.expires_at <= ts:
            await self._repo.revoke_token(row, revoked_at=ts)
            return RefreshOutcome(error_message="Refresh token expired.", requires_commit=True)

        if user is None or not user.is_active:
            await self._repo.revoke_family(row.family_id, revoked_at=ts)
            return RefreshOutcome(error_message="Account is inactive.", requires_commit=True)

        new_raw_refresh = generate_refresh_token()
        new_row = await self._repo.create_refresh_token(
            user_id=user.id,
            family_id=row.family_id,
            token_hash=hash_refresh_token(new_raw_refresh),
            expires_at=ts + timedelta(days=self._refresh_days()),
            user_agent=user_agent,
        )
        await self._repo.revoke_token(row, revoked_at=ts, replaced_by_id=new_row.id)

        access = create_access_token(
            user_id=user.id,
            username=user.username,
            role=user.role,
            secret_key=self._secret(),
            expire_minutes=self._access_minutes(),
            token_version=user.token_version,
            now=ts,
        )
        return RefreshOutcome(
            session=IssuedSession(
                user=user,
                access_token=access,
                refresh_token=new_raw_refresh,
                csrf_token=generate_csrf_token(),
            ),
            requires_commit=True,
        )

    async def logout(self, raw_refresh_token: str | None, *, now: datetime | None = None) -> None:
        """Revoke the refresh token family associated with the current session cookie."""
        if not raw_refresh_token or not raw_refresh_token.strip():
            return
        ts = now or datetime.now(UTC)
        row = await self._repo.get_refresh_token_by_hash_for_update(hash_refresh_token(raw_refresh_token))
        if row is not None:
            await self._repo.revoke_family(row.family_id, revoked_at=ts)

    async def logout_all(self, user_id: uuid.UUID, *, now: datetime | None = None) -> int:
        """Revoke all active refresh token families and bump ``token_version`` to kill access JWTs."""
        ts = now or datetime.now(UTC)
        await self._repo.bump_token_version(user_id)
        return await self._repo.revoke_all_for_user(user_id, revoked_at=ts)

    async def authenticate_access_token(
        self,
        access_token: str | None,
        *,
        now: datetime | None = None,
    ) -> User:
        """Validate an access JWT and confirm the user is still active with matching ``token_version``."""
        if not access_token:
            raise UnauthorizedError("Authentication required.")
        claims = decode_access_token(access_token, secret_key=self._secret(), now=now)
        user = await self._repo.get_user_by_id(claims.user_id)
        if user is None or not user.is_active or user.token_version != claims.token_version:
            raise UnauthorizedError("User session is no longer valid.")
        return user
