"""FastAPI dependency providers shared across routers."""

from fastapi import Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.exceptions import ForbiddenError, UnauthorizedError
from app.core.security import verify_csrf_tokens
from app.db.models.auth import User
from app.db.session import get_db_session
from app.infra.aodp_rest_client import AodpPriceFetcherProtocol, AodpRestClient
from app.infra.nats_bus import EventBus, NullEventBus
from app.repositories.auth_repo import AuthRepository
from app.repositories.catalog_repo import CatalogRepository
from app.repositories.market_repo import MarketRepository
from app.repositories.math_repo import MathRepository
from app.repositories.tracking_repo import TrackingRepository
from app.services.auth_service import AuthService, LoginRateLimiter
from app.services.ingest_service import IngestService
from app.services.market_service import MarketService
from app.services.math_service import AodpCooldownTracker, MathService
from app.services.order_watcher_service import TrackedOrderService

ACCESS_COOKIE_NAME = "albion_access_token"
REFRESH_COOKIE_NAME = "albion_refresh_token"
CSRF_COOKIE_NAME = "albion_csrf_token"
CSRF_HEADER_NAME = "x-csrf-token"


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


def get_aodp_rest_client(request: Request) -> AodpPriceFetcherProtocol:
    """Return the app-scoped ``AodpPriceFetcherProtocol`` client."""
    client: AodpPriceFetcherProtocol | None = getattr(request.app.state, "aodp_rest_client", None)
    if client is None:
        client = AodpRestClient(base_url=settings.resolved_aodp_rest_url())
        request.app.state.aodp_rest_client = client
    return client


def get_aodp_cooldown_tracker(request: Request) -> AodpCooldownTracker:
    """Return the app-scoped ``AodpCooldownTracker``."""
    tracker: AodpCooldownTracker | None = getattr(request.app.state, "aodp_cooldown_tracker", None)
    if tracker is None:
        tracker = AodpCooldownTracker()
        request.app.state.aodp_cooldown_tracker = tracker
    return tracker


def get_math_service(
    session: AsyncSession = Depends(get_db_session),
    aodp_client: AodpPriceFetcherProtocol = Depends(get_aodp_rest_client),
    cooldown_tracker: AodpCooldownTracker = Depends(get_aodp_cooldown_tracker),
) -> MathService:
    """Construct a ``MathService`` scoped to the current request session."""
    return MathService(
        market_repo=MarketRepository(session),
        math_repo=MathRepository(session),
        catalog_repo=CatalogRepository(session),
        tracking_repo=TrackingRepository(session),
        aodp_client=aodp_client,
        cooldown_tracker=cooldown_tracker,
    )


def get_login_rate_limiter(request: Request) -> LoginRateLimiter:
    """Return the app-scoped sliding-window login rate limiter."""
    limiter: LoginRateLimiter | None = getattr(request.app.state, "login_rate_limiter", None)
    if limiter is None:
        limiter = LoginRateLimiter()
        request.app.state.login_rate_limiter = limiter
    return limiter


def get_auth_service(
    session: AsyncSession = Depends(get_db_session),
    rate_limiter: LoginRateLimiter = Depends(get_login_rate_limiter),
) -> AuthService:
    """Construct an ``AuthService`` scoped to the current request session."""
    return AuthService(repo=AuthRepository(session), rate_limiter=rate_limiter)


async def get_current_user(
    request: Request,
    auth_service: AuthService = Depends(get_auth_service),
) -> User:
    """Authenticate the current user from the ``HttpOnly`` access token cookie."""
    token = request.cookies.get(ACCESS_COOKIE_NAME)
    return await auth_service.authenticate_access_token(token)


async def get_optional_current_user(
    request: Request,
    auth_service: AuthService = Depends(get_auth_service),
) -> User | None:
    """Return the authenticated user if a valid access cookie is present, else ``None``."""
    token = request.cookies.get(ACCESS_COOKIE_NAME)
    if not token:
        return None
    try:
        return await auth_service.authenticate_access_token(token)
    except UnauthorizedError:
        return None


def verify_csrf(request: Request) -> None:
    """Verify double-submit CSRF cookie vs ``X-CSRF-Token`` header on state-changing routes."""
    cookie_val = request.cookies.get(CSRF_COOKIE_NAME)
    header_val = request.headers.get(CSRF_HEADER_NAME)
    if not verify_csrf_tokens(cookie_val, header_val):
        raise ForbiddenError("Invalid or missing CSRF token.")
