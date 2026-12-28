"""CLI script to synchronize ``items``, ``locations``, and ``crafting_recipes`` from ``ao-bin-dumps``.

Usage (Windows PowerShell):
    .\\.venv\\Scripts\\python.exe -m scripts.sync_catalog
    .\\.venv\\Scripts\\python.exe -m scripts.sync_catalog --recipes-only
    .\\.venv\\Scripts\\python.exe -m scripts.sync_catalog --skip-recipes
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
from collections.abc import Sequence

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.infra.dumps_fetcher import DumpsFetcher
from app.repositories.catalog_repo import CatalogRepository
from app.repositories.math_repo import MathRepository
from app.services.catalog_service import CatalogService, CatalogSyncResult

logger = logging.getLogger("sync_catalog")


def _resolve_database_url() -> str:
    override = os.environ.get("DATABASE_URL_OVERRIDE", "").strip()
    if override:
        return override
    from app.core.config import settings

    return settings.DATABASE_URL


async def run_sync(
    database_url: str,
    *,
    include_catalog: bool = True,
    include_recipes: bool = True,
) -> CatalogSyncResult:
    """Run one idempotent catalog/recipes sync transaction against ``database_url``."""
    engine = create_async_engine(database_url, poolclass=NullPool)
    session_factory = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)
    try:
        async with session_factory() as session:
            service = CatalogService(
                CatalogRepository(session),
                DumpsFetcher(),
                math_repo=MathRepository(session) if include_recipes else None,
            )
            result = await service.sync_all(
                include_catalog=include_catalog,
                include_recipes=include_recipes,
            )
            await session.commit()
            return result
    finally:
        await engine.dispose()


def _parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Sync Albion catalog and crafting recipes from ao-bin-dumps.")
    group = parser.add_mutually_exclusive_group()
    group.add_argument(
        "--recipes-only",
        action="store_true",
        help="Sync only crafting_recipes from items.xml (skip items.json and world.txt).",
    )
    group.add_argument(
        "--skip-recipes",
        action="store_true",
        help="Sync only items and locations (skip items.xml recipe parsing).",
    )
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint."""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    args = _parse_args(argv)
    database_url = _resolve_database_url()
    result = asyncio.run(
        run_sync(
            database_url,
            include_catalog=not args.recipes_only,
            include_recipes=not args.skip_recipes,
        )
    )
    logger.info(
        "Catalog sync complete: %d items, %d locations, %d recipes upserted.",
        result.items_upserted,
        result.locations_upserted,
        result.recipes_upserted,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
