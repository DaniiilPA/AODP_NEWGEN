"""CLI script to synchronize ``items`` and ``locations`` from ``ao-bin-dumps``.

Usage (Windows PowerShell):
    .\\.venv\\Scripts\\python.exe scripts/sync_catalog.py
"""

from __future__ import annotations

import asyncio
import logging
import os

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.infra.dumps_fetcher import DumpsFetcher
from app.repositories.catalog_repo import CatalogRepository
from app.services.catalog_service import CatalogService, CatalogSyncResult

logger = logging.getLogger("sync_catalog")


def _resolve_database_url() -> str:
    override = os.environ.get("DATABASE_URL_OVERRIDE", "").strip()
    if override:
        return override
    from app.core.config import settings

    return settings.DATABASE_URL


async def run_sync(database_url: str) -> CatalogSyncResult:
    """Run one idempotent catalog sync transaction against ``database_url``."""
    engine = create_async_engine(database_url, poolclass=NullPool)
    session_factory = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)
    try:
        async with session_factory() as session:
            service = CatalogService(CatalogRepository(session), DumpsFetcher())
            result = await service.sync_all()
            await session.commit()
            return result
    finally:
        await engine.dispose()


def main() -> int:
    """CLI entrypoint."""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    database_url = _resolve_database_url()
    result = asyncio.run(run_sync(database_url))
    logger.info(
        "Catalog sync complete: %d items, %d locations upserted.",
        result.items_upserted,
        result.locations_upserted,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
