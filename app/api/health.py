"""Health and readiness probe endpoints."""

from fastapi import APIRouter, Depends, HTTPException

from app.api.dependencies import get_ingest_service
from app.services.ingest_service import IngestService

router = APIRouter(tags=["health"])


@router.get("/health")
async def health_check() -> dict[str, str]:
    """Liveness probe confirming the API process is responsive."""
    return {"status": "ok"}


@router.get("/health/ready")
async def readiness_check(
    ingest_service: IngestService = Depends(get_ingest_service),
) -> dict[str, str]:
    """Readiness probe verifying PostgreSQL connectivity."""
    try:
        await ingest_service.ping_db()
    except Exception as exc:
        raise HTTPException(status_code=503, detail="Database unavailable") from exc
    return {"status": "ready"}
