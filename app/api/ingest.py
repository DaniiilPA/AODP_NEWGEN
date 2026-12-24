"""Private HTTP ingest endpoints compatible with ``albiondata-client -i``."""

import hmac
import json
import logging
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import ValidationError as PydanticValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies import get_ingest_service, get_tracked_order_service
from app.core.config import settings
from app.core.exceptions import UnauthorizedIngestError
from app.db.session import get_db_session
from app.schemas.aodp import (
    HttpMarketOrdersUpload,
    MyOrdersIngestPayload,
    RawGoldPricePayload,
    RawMarketHistoryPayload,
)
from app.schemas.tracking import MyOrdersSyncResponse
from app.services.ingest_service import IngestService
from app.services.order_watcher_service import TrackedOrderService

logger = logging.getLogger(__name__)

router = APIRouter(tags=["ingest"])


def _verify_secret(secret_prefix: str) -> str:
    """Validate URL secret prefix against all configured tokens using constant-time comparison."""
    candidate = secret_prefix.encode("utf-8")
    matched_label: str | None = None
    for label, expected in settings.resolved_ingest_secrets().items():
        if hmac.compare_digest(candidate, expected.encode("utf-8")):
            matched_label = label
    if matched_label is None:
        logger.warning("Rejected private ingest request with invalid secret prefix.")
        raise UnauthorizedIngestError("Invalid ingest secret")
    return matched_label


async def _read_bounded_json(request: Request, max_bytes: int) -> Any:
    """Read and decode a JSON request body while strictly enforcing ``max_bytes``."""
    content_length_raw = request.headers.get("content-length")
    if content_length_raw is not None:
        try:
            content_length = int(content_length_raw)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="Invalid Content-Length header") from exc
        if content_length < 0:
            raise HTTPException(status_code=400, detail="Invalid Content-Length header")
        if content_length > max_bytes:
            raise HTTPException(status_code=413, detail="Request body too large")

    chunks: list[bytes] = []
    total_bytes = 0
    async for chunk in request.stream():
        total_bytes += len(chunk)
        if total_bytes > max_bytes:
            raise HTTPException(status_code=413, detail="Request body too large")
        chunks.append(chunk)

    try:
        return json.loads(b"".join(chunks).decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError) as exc:
        raise HTTPException(status_code=400, detail="Invalid JSON payload") from exc


@router.post("/{secret_prefix}/marketorders.ingest")
async def ingest_market_orders(
    secret_prefix: str,
    request: Request,
    session: AsyncSession = Depends(get_db_session),
    service: IngestService = Depends(get_ingest_service),
    tracked_service: TrackedOrderService = Depends(get_tracked_order_service),
) -> dict[str, int | str]:
    """Receive live market order batches from ``albiondata-client -i``."""
    client_label = _verify_secret(secret_prefix)
    raw = await _read_bounded_json(request, settings.INGEST_MAX_BODY_BYTES)
    try:
        payload = HttpMarketOrdersUpload.model_validate(raw)
    except PydanticValidationError as exc:
        raise HTTPException(status_code=422, detail="Invalid market orders payload") from exc

    stats, persisted = await service.ingest_orders(payload.Orders, source="my_client")
    await tracked_service.record_client_heartbeat(client_label=client_label, endpoint="marketorders.ingest")
    await session.commit()

    # Run outbid clearing in a separate transaction after releasing market_orders locks
    # to prevent AB-BA deadlocks (40P01) with myorders.ingest / PATCH status='done'.
    resolved_events = []
    if stats.verified_scope is not None:
        try:
            resolved_events = await tracked_service.resolve_cleared_outbids(
                item_id=stats.verified_scope.item_id,
                location_id=stats.verified_scope.location_id,
                auction_type=stats.verified_scope.auction_type,
                observed_qualities=stats.verified_scope.observed_qualities,
            )
            if resolved_events:
                await session.commit()
            else:
                await session.rollback()
        except Exception:
            await session.rollback()
            logger.exception(
                "Failed resolving cleared outbids after marketorders.ingest (item=%s, location=%s, side=%s).",
                stats.verified_scope.item_id,
                stats.verified_scope.location_id,
                stats.verified_scope.auction_type,
            )
            resolved_events = []

    if resolved_events:
        await tracked_service.notify_resolved(resolved_events)
        await tracked_service.notify_changed("competitors_cleared")
    await service.publish_orders(persisted)

    return {
        "status": "ok",
        "received": stats.received,
        "accepted": stats.accepted,
        "skipped": stats.skipped,
    }


@router.post("/{secret_prefix}/markethistories.ingest")
async def ingest_market_histories(
    secret_prefix: str,
    request: Request,
    session: AsyncSession = Depends(get_db_session),
    service: IngestService = Depends(get_ingest_service),
    tracked_service: TrackedOrderService = Depends(get_tracked_order_service),
) -> dict[str, int | str]:
    """Receive market history payloads from ``albiondata-client -i``."""
    client_label = _verify_secret(secret_prefix)
    raw = await _read_bounded_json(request, settings.INGEST_MAX_BODY_BYTES)
    try:
        payload = RawMarketHistoryPayload.model_validate(raw)
    except PydanticValidationError as exc:
        raise HTTPException(status_code=422, detail="Invalid market history payload") from exc

    stats, persisted = await service.ingest_histories([payload], source="my_client")
    await tracked_service.record_client_heartbeat(client_label=client_label, endpoint="markethistories.ingest")
    await session.commit()
    await service.publish_histories(persisted)

    return {
        "status": "ok",
        "received": stats.received,
        "accepted": stats.accepted,
        "skipped": stats.skipped,
    }


@router.post("/{secret_prefix}/goldprices.ingest")
async def ingest_gold_prices(
    secret_prefix: str,
    request: Request,
    session: AsyncSession = Depends(get_db_session),
    service: IngestService = Depends(get_ingest_service),
    tracked_service: TrackedOrderService = Depends(get_tracked_order_service),
) -> dict[str, int | str]:
    """Receive gold price payloads from ``albiondata-client -i``."""
    client_label = _verify_secret(secret_prefix)
    raw = await _read_bounded_json(request, settings.INGEST_MAX_BODY_BYTES)
    try:
        payload = RawGoldPricePayload.model_validate(raw)
    except PydanticValidationError as exc:
        raise HTTPException(status_code=422, detail="Invalid gold prices payload") from exc

    stats = await service.ingest_gold_prices(payload)
    await tracked_service.record_client_heartbeat(client_label=client_label, endpoint="goldprices.ingest")
    await session.commit()

    return {
        "status": "ok",
        "received": stats.received,
        "accepted": stats.accepted,
        "skipped": stats.skipped,
    }


@router.post("/{secret_prefix}/myorders.ingest", response_model=MyOrdersSyncResponse)
async def ingest_my_orders(
    secret_prefix: str,
    request: Request,
    session: AsyncSession = Depends(get_db_session),
    tracked_service: TrackedOrderService = Depends(get_tracked_order_service),
) -> MyOrdersSyncResponse:
    """Sync own-order snapshots (from future ``albiondata-client`` fork) into ``tracked_orders``."""
    client_label = _verify_secret(secret_prefix)
    raw = await _read_bounded_json(request, settings.INGEST_MAX_BODY_BYTES)
    try:
        payload = MyOrdersIngestPayload.model_validate(raw)
    except PydanticValidationError as exc:
        raise HTTPException(status_code=422, detail="Invalid my orders payload") from exc

    result, resolved_events = await tracked_service.sync_my_orders(
        auction_type=payload.AuctionType,
        raw_orders=payload.Orders,
        is_full_snapshot=payload.IsFullSnapshot,
        character_name=payload.CharacterName,
        location_id=payload.LocationId,
    )
    await tracked_service.record_client_heartbeat(client_label=client_label, endpoint="myorders.ingest")
    await session.commit()
    if resolved_events:
        await tracked_service.notify_resolved(resolved_events)
    await tracked_service.notify_changed("myorders_synced")
    return result
