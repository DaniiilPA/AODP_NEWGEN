from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import AsyncGenerator
from pathlib import Path
from typing import TYPE_CHECKING

# Ensure valid INGEST_SECRET exists even in environments without a .env file,
# and isolate tests from any developer-local INGEST_SECRETS / ENV in .env.
os.environ.setdefault(
    "INGEST_SECRET",
    "pytest-ephemeral-ingest-secret-at-least-32-chars-000000",
)
os.environ.setdefault("INGEST_SECRETS", "")
os.environ.setdefault("ENV", "dev")

import pytest
import pytest_asyncio

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from pydantic import BaseModel
    from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

PROJECT_ROOT = Path(__file__).resolve().parents[1]


class FakeEventBus:
    """In-memory test double recording published events and dispatching subscribers."""

    def __init__(self) -> None:
        self.published: list[tuple[str, BaseModel]] = []
        self._handlers: dict[str, list[Callable[[bytes], Awaitable[None]]]] = {}

    @property
    def is_connected(self) -> bool:
        return True

    async def connect(self) -> None:
        return None

    async def close(self) -> None:
        return None

    async def publish(self, subject: str, event: BaseModel) -> None:
        self.published.append((subject, event))
        raw = event.model_dump_json().encode("utf-8")
        for handler in self._handlers.get(subject, []):
            await handler(raw)

    async def subscribe(self, subject: str, handler: Callable[[bytes], Awaitable[None]]) -> None:
        self._handlers.setdefault(subject, []).append(handler)


@pytest.fixture
def fake_event_bus() -> FakeEventBus:
    """Provide an isolated in-memory ``FakeEventBus`` per test."""
    return FakeEventBus()


def _assert_safe_test_db_url(url: str) -> None:
    from sqlalchemy.engine import make_url

    parsed = make_url(url)
    db_name = parsed.database or ""
    if not db_name.endswith("_test"):
        raise RuntimeError(
            f"Refusing to run tests against non-test database '{db_name}'. "
            "TEST_DATABASE_URL must point to a database ending with '_test'."
        )


@pytest.fixture(scope="session")
def migrated_test_db() -> str:
    """Apply Alembic migrations once per session against the isolated *_test database."""
    from app.core.config import settings

    test_url = settings.TEST_DATABASE_URL
    _assert_safe_test_db_url(test_url)

    env = os.environ.copy()
    env["ALEMBIC_DATABASE_URL"] = test_url

    result = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=str(PROJECT_ROOT),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if result.returncode != 0:
        from sqlalchemy.engine import make_url

        safe_url = make_url(test_url).render_as_string(hide_password=True)
        raise RuntimeError(
            f"Failed to run 'alembic upgrade head' against TEST_DATABASE_URL ({safe_url}). "
            "Ensure PostgreSQL is running and database exists.\n"
            f"STDOUT:\n{result.stdout}\nSTDERR:\n{result.stderr}"
        )
    return test_url


@pytest_asyncio.fixture(scope="session")
async def test_engine(migrated_test_db: str) -> AsyncGenerator[AsyncEngine, None]:
    from sqlalchemy.ext.asyncio import create_async_engine
    from sqlalchemy.pool import NullPool

    engine = create_async_engine(migrated_test_db, poolclass=NullPool)
    try:
        yield engine
    finally:
        await engine.dispose()


@pytest_asyncio.fixture
async def db_session(test_engine: AsyncEngine) -> AsyncGenerator[AsyncSession, None]:
    """Per-test AsyncSession isolated via outer transaction + SAVEPOINT rollback."""
    from sqlalchemy.ext.asyncio import AsyncSession

    async with test_engine.connect() as connection:
        transaction = await connection.begin()
        session = AsyncSession(
            bind=connection,
            expire_on_commit=False,
            join_transaction_mode="create_savepoint",
        )
        try:
            yield session
        finally:
            await session.close()
            if transaction.is_active:
                await transaction.rollback()
