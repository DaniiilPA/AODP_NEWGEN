"""FastAPI dependency providers shared across routers."""

from fastapi import Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.session import get_db_session
from app.infra.nats_bus import EventBus, NullEventBus
from app.repositories.catalog_repo import CatalogRepository
from app.repositories.market_repo import MarketRepository
from app.repositories.tracking_repo import TrackingRepository
from app.services.ingest_service import IngestService
from app.services.market_service import MarketService
from app.services.order_watcher_service import TrackedOrderService


def get_event_bus(request: Request) -> EventBus:
    """Return the app-scoped ``EventBus`` initialized in FastAPI lifespan."""
    bus: EventBus | None = getattr(request.app.state, "event_bus", None)
    if bus is None:
        return NullEventBus()
    return bus


def get_ingest_service(
    session: AsyncSession = Depends(get_db_session),
    event_bus: EventBus = Depends(get_event_bus),
) -> IngestService:
    """Construct an ``IngestService`` scoped to the current request session."""
    return IngestService(
        market_repo=MarketRepository(session),
        catalog_repo=CatalogRepository(session),
        event_bus=event_bus,
    )


def get_market_service(
    session: AsyncSession = Depends(get_db_session),
) -> MarketService:
    """Construct a read-only ``MarketService`` scoped to the current request session."""
    return MarketService(market_repo=MarketRepository(session))


def get_tracked_order_service(
    session: AsyncSession = Depends(get_db_session),
    event_bus: EventBus = Depends(get_event_bus),
) -> TrackedOrderService:
    """Construct a ``TrackedOrderService`` scoped to the current request session."""
    return TrackedOrderService(
        repo=TrackingRepository(session),
        event_bus=event_bus,
        market_repo=MarketRepository(session),
    )
