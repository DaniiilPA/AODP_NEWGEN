"""Health and readiness probe endpoints."""

from fastapi import APIRouter, Depends, HTTPException, Request

from app.api.dependencies import get_ingest_service
from app.services.ingest_service import IngestService

router = APIRouter(tags=["health"])


@router.get("/health")
async def health_check() -> dict[str, str]:
    """Liveness probe confirming the API process is responsive."""
    return {"status": "ok"}


@router.get("/health/ready")
async def readiness_check(
    request: Request,
    ingest_service: IngestService = Depends(get_ingest_service),
) -> dict[str, str]:
    """Readiness probe verifying PostgreSQL (and internal NATS in ``prod``)."""
    try:
        await ingest_service.ping_db()
    except Exception as exc:
        raise HTTPException(status_code=503, detail="Database unavailable") from exc

    env = getattr(request.app.state, "env", "dev")
    event_bus = getattr(request.app.state, "event_bus", None)
    if env == "prod" and (event_bus is None or not event_bus.is_connected):
        raise HTTPException(status_code=503, detail="Internal NATS unavailable")
    return {"status": "ready"}
