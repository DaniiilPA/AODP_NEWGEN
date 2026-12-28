"""FastAPI application factory and lifespan management."""

import logging
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from app.api.auth import router as auth_router
from app.api.dashboard import STATIC_DIR
from app.api.dashboard import router as dashboard_router
from app.api.health import router as health_router
from app.api.ingest import router as ingest_router
from app.api.market import router as market_router
from app.api.math import router as math_router
from app.api.tracked_orders import router as tracked_orders_router
from app.core.config import settings
from app.core.exceptions import AppException
from app.db.session import dispose_engine
from app.infra.aodp_rest_client import AodpPriceFetcherProtocol, AodpRestClient
from app.infra.nats_bus import EventBus, NatsEventBus, NullEventBus
from app.services.auth_service import LoginRateLimiter
from app.services.math_service import AodpCooldownTracker

logger = logging.getLogger(__name__)


def create_app(
    *,
    event_bus: EventBus | None = None,
    aodp_client: AodpPriceFetcherProtocol | None = None,
    env: str | None = None,
) -> FastAPI:
    """Create and configure the FastAPI application instance."""
    runtime_env = env if env is not None else settings.ENV
    is_prod = runtime_env == "prod"

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
        logging.basicConfig(level=settings.LOG_LEVEL, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
        owns_bus = event_bus is None
        bus: EventBus
        if event_bus is not None:
            bus = event_bus
        else:
            candidate = NatsEventBus(settings.LOCAL_NATS_URL)
            try:
                await candidate.connect()
                bus = candidate
            except Exception as exc:
                if is_prod:
                    logger.error("Failed to connect to local NATS in ENV=prod (%s); aborting startup.", exc)
                    raise
                logger.warning("Failed to connect to local NATS at startup (%s); falling back to NullEventBus.", exc)
                bus = NullEventBus()
        app.state.event_bus = bus
        app.state.env = runtime_env
        app.state.aodp_rest_client = aodp_client or AodpRestClient(base_url=settings.resolved_aodp_rest_url())
        app.state.aodp_cooldown_tracker = AodpCooldownTracker()
        app.state.login_rate_limiter = LoginRateLimiter()
        try:
            yield
        finally:
            if owns_bus:
                await bus.close()
            await dispose_engine()

    app = FastAPI(
        title="Albion Market Platform API",
        version="0.1.0",
        lifespan=lifespan,
        docs_url=None if is_prod else "/docs",
        redoc_url=None if is_prod else "/redoc",
        openapi_url=None if is_prod else "/openapi.json",
    )
    app.state.env = runtime_env

    @app.exception_handler(AppException)
    async def handle_app_exception(_request: Request, exc: AppException) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code,
            content={"code": exc.code, "message": exc.message},
        )

    app.include_router(health_router)
    app.include_router(auth_router)
    app.include_router(dashboard_router)
    app.include_router(ingest_router)
    app.include_router(market_router)
    app.include_router(math_router)
    app.include_router(tracked_orders_router)
    if STATIC_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
    return app


app = create_app()
