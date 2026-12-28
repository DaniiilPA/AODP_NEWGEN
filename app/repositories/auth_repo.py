"""PostgreSQL repository for ``users`` and ``refresh_tokens``."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta

from sqlalchemy import delete, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import ConflictError, ValidationError
from app.db.models.auth import RefreshToken, User


def normalize_username(raw: str) -> str:
    """Normalize usernames to trimmed lowercase for consistent lookup and uniqueness."""
    return raw.strip().lower()


class AuthRepository:
    """Data-access layer for user accounts and hashed refresh tokens."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def release_read_transaction(self) -> None:
        """End a read-only transaction so the pooled connection returns before slow CPU work."""
        if self._session.in_transaction():
            await self._session.commit()

    # --- Users ---

    async def get_user_by_username(self, username: str) -> User | None:
        """Fetch a user by normalized lowercase username."""
        norm = normalize_username(username)
        if not norm:
            return None
        result = await self._session.execute(select(User).where(User.username == norm))
        return result.scalar_one_or_none()

    async def get_user_by_id(self, user_id: uuid.UUID) -> User | None:
        """Fetch a user by UUID primary key."""
        return await self._session.get(User, user_id)

    async def get_user_by_id_fresh(self, user_id: uuid.UUID, *, for_share: bool = False) -> User | None:
        """Fetch a user directly from PostgreSQL bypassing identity-map cache (optionally ``FOR SHARE``)."""
        stmt = select(User).where(User.id == user_id).execution_options(populate_existing=True)
        if for_share:
            stmt = stmt.with_for_update(read=True)
        return (await self._session.execute(stmt)).scalar_one_or_none()

    async def list_users(self) -> list[User]:
        """List all provisioned users ordered by creation date."""
        stmt = select(User).order_by(User.created_at.asc(), User.username.asc())
        return list((await self._session.execute(stmt)).scalars().all())

    async def create_user(
        self,
        *,
        username: str,
        display_name: str,
        password_hash: str,
        role: str = "member",
    ) -> User:
        """Insert a new team user account."""
        norm = normalize_username(username)
        if len(norm) < 2 or len(norm) > 64:
            raise ValidationError("Username must be between 2 and 64 characters.")
        row = User(
            username=norm,
            display_name=display_name.strip()[:128] or norm,
            password_hash=password_hash,
            role=role,
            is_active=True,
        )
        try:
            async with self._session.begin_nested():
                self._session.add(row)
                await self._session.flush()
        except IntegrityError as exc:
            raise ConflictError(f"User '{norm}' already exists.") from exc
        await self._session.refresh(row)
        return row

    async def update_password_hash(self, user: User, password_hash: str) -> User:
        """Persist a new scrypt password hash for ``user``."""
        user.password_hash = password_hash
        await self._session.flush()
        await self._session.refresh(user)
        return user

    async def set_user_active(self, user: User, *, is_active: bool) -> User:
        """Enable or deactivate a user account."""
        user.is_active = is_active
        await self._session.flush()
        await self._session.refresh(user)
        return user

    async def bump_token_version(self, user_id: uuid.UUID) -> int | None:
        """Atomically increment ``users.token_version`` to immediately revoke active access JWTs."""
        stmt = (
            update(User)
            .where(User.id == user_id)
            .values(token_version=User.token_version + 1)
            .returning(User.token_version)
        )
        new_version = (await self._session.execute(stmt)).scalar_one_or_none()
        await self._session.flush()
        # Keep identity-map User instance synchronized if already loaded in this session.
        loaded = self._session.identity_map.get((User, (user_id,), None))
        if loaded is not None and new_version is not None:
            await self._session.refresh(loaded)
        return int(new_version) if new_version is not None else None

    # --- Refresh Tokens ---

    async def create_refresh_token(
        self,
        *,
        user_id: uuid.UUID,
        family_id: uuid.UUID,
        token_hash: str,
        expires_at: datetime,
        user_agent: str | None = None,
    ) -> RefreshToken:
        """Store a SHA-256 hashed refresh token belonging to ``family_id``."""
        ua = user_agent.strip()[:256] if user_agent and user_agent.strip() else None
        row = RefreshToken(
            user_id=user_id,
            family_id=family_id,
            token_hash=token_hash,
            expires_at=expires_at,
            user_agent=ua,
        )
        self._session.add(row)
        await self._session.flush()
        await self._session.refresh(row)
        return row

    async def get_refresh_token_user_id_by_hash(self, token_hash: str) -> uuid.UUID | None:
        """Unlocked lookup of ``user_id`` for a refresh token hash to establish ``users -> refresh_tokens`` lock order."""
        stmt = select(RefreshToken.user_id).where(RefreshToken.token_hash == token_hash)
        return (await self._session.execute(stmt)).scalar_one_or_none()

    async def get_refresh_token_by_hash_for_update(self, token_hash: str) -> RefreshToken | None:
        """Lock and fetch a refresh token row by its SHA-256 hex digest."""
        stmt = select(RefreshToken).where(RefreshToken.token_hash == token_hash).with_for_update()
        return (await self._session.execute(stmt)).scalar_one_or_none()

    async def revoke_token(
        self,
        token_row: RefreshToken,
        *,
        revoked_at: datetime,
        replaced_by_id: uuid.UUID | None = None,
    ) -> None:
        """Mark a single refresh token as revoked (and optionally rotated to ``replaced_by_id``)."""
        token_row.revoked_at = revoked_at
        if replaced_by_id is not None:
            token_row.replaced_by_id = replaced_by_id
        await self._session.flush()

    async def revoke_family(self, family_id: uuid.UUID, *, revoked_at: datetime) -> int:
        """Revoke all active refresh tokens in ``family_id`` (called on reuse detection or logout)."""
        stmt = (
            update(RefreshToken)
            .where(RefreshToken.family_id == family_id, RefreshToken.revoked_at.is_(None))
            .values(revoked_at=revoked_at)
        )
        result = await self._session.execute(stmt)
        await self._session.flush()
        return int(result.rowcount or 0)  # type: ignore[attr-defined]

    async def revoke_all_for_user(self, user_id: uuid.UUID, *, revoked_at: datetime) -> int:
        """Revoke all active refresh tokens for ``user_id`` (logout-all, password change, deactivation)."""
        stmt = (
            update(RefreshToken)
            .where(RefreshToken.user_id == user_id, RefreshToken.revoked_at.is_(None))
            .values(revoked_at=revoked_at)
        )
        result = await self._session.execute(stmt)
        await self._session.flush()
        return int(result.rowcount or 0)  # type: ignore[attr-defined]

    async def cleanup_expired_refresh_tokens(self, *, retention_days: int, now: datetime) -> int:
        """Purge expired or revoked refresh tokens past their full expiry + retention window."""
        cutoff = now - timedelta(days=retention_days)
        stmt = delete(RefreshToken).where(
            or_(
                RefreshToken.expires_at < cutoff,
                (RefreshToken.revoked_at.is_not(None))
                & (RefreshToken.revoked_at < cutoff)
                & (RefreshToken.expires_at < now),
            )
        )
        result = await self._session.execute(stmt)
        await self._session.flush()
        return int(result.rowcount or 0)  # type: ignore[attr-defined]
