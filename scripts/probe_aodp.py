"""Live AODP NATS prober and local HTTP ``-i`` capture server for Stage 0.

Examples (Windows PowerShell):
    .\\.venv\\Scripts\\python.exe scripts/probe_aodp.py nats --server europe --samples 3 --timeout 45
    .\\.venv\\Scripts\\python.exe scripts/probe_aodp.py http --host 127.0.0.1 --port 8080 --secret my-local-secret
"""

from __future__ import annotations

import argparse
import asyncio
import hmac
import json
import logging
from collections.abc import Awaitable, Callable, Sequence
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Request

logger = logging.getLogger("probe_aodp")

AODP_SUBJECTS: tuple[str, ...] = (
    "marketorders.deduped",
    "markethistories.deduped",
    "goldprices.deduped",
)

ALLOWED_INGEST_ENDPOINTS: frozenset[str] = frozenset(
    {
        "marketorders.ingest",
        "markethistories.ingest",
        "goldprices.ingest",
        "myorders.ingest",
    }
)

# Kept self-contained so running this script never requires INGEST_SECRET / .env.
DEFAULT_AODP_NATS_PORTS: dict[str, int] = {
    "west": 4222,
    "east": 24222,
    "europe": 34222,
}


def resolve_nats_url(server: str = "europe", explicit_url: str | None = None) -> str:
    """Return explicit AODP NATS URL or derive it from the region name."""
    if explicit_url:
        return explicit_url
    normalized = server.strip().lower()
    if normalized not in DEFAULT_AODP_NATS_PORTS:
        supported = ", ".join(sorted(DEFAULT_AODP_NATS_PORTS))
        raise ValueError(f"Unsupported Albion server '{server}'. Expected one of: {supported}.")
    port = DEFAULT_AODP_NATS_PORTS[normalized]
    return f"nats://public:thenewalbiondata@nats.albion-online-data.com:{port}"


def decode_json_payload(raw: bytes) -> Any | None:
    """Decode UTF-8 JSON bytes, logging and returning ``None`` on malformed payloads."""
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        logger.warning("Skipping non-UTF-8 payload (%d bytes): %s", len(raw), exc)
        return None
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        logger.warning("Skipping malformed JSON payload (%d bytes): %s", len(raw), exc)
        return None


def save_fixture(output_dir: Path, filename: str, payload: Any) -> Path:
    """Write a JSON fixture file encoded as UTF-8 with LF line endings."""
    output_dir.mkdir(parents=True, exist_ok=True)
    target = output_dir / filename
    target.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")
    return target


def summarize_market_order(order: dict[str, Any]) -> dict[str, Any]:
    """Return key diagnostic fields for inspecting live market order contracts."""
    location_id = order.get("LocationId")
    return {
        "Id": order.get("Id"),
        "ItemTypeId": order.get("ItemTypeId"),
        "LocationId": location_id,
        "LocationIdType": type(location_id).__name__,
        "QualityLevel": order.get("QualityLevel"),
        "EnchantmentLevel": order.get("EnchantmentLevel"),
        "UnitPriceSilver": order.get("UnitPriceSilver"),
        "Amount": order.get("Amount"),
        "AuctionType": order.get("AuctionType"),
        "Expires": order.get("Expires"),
    }


async def probe_nats(
    url: str,
    subjects: Sequence[str],
    samples_per_subject: int = 3,
    timeout_seconds: float = 60.0,
    output_dir: Path = Path("tests/fixtures"),
) -> dict[str, list[Any]]:
    """Subscribe to AODP NATS subjects, capture samples, and save them as fixtures."""
    import nats

    if samples_per_subject < 1:
        raise ValueError("samples_per_subject must be >= 1")
    if timeout_seconds <= 0:
        raise ValueError("timeout_seconds must be > 0")

    unique_subjects = tuple(dict.fromkeys(subjects))
    collected: dict[str, list[Any]] = {subject: [] for subject in unique_subjects}
    done_event = asyncio.Event()

    def _make_handler(subject: str) -> Callable[[Any], Awaitable[None]]:
        async def _handle_message(msg: Any) -> None:
            bucket = collected[subject]
            if len(bucket) >= samples_per_subject:
                return
            payload = decode_json_payload(msg.data)
            if payload is None:
                return
            bucket.append(payload)
            logger.info("Captured %s sample %d/%d", subject, len(bucket), samples_per_subject)
            if all(len(items) >= samples_per_subject for items in collected.values()):
                done_event.set()

        return _handle_message

    logger.info("Connecting to AODP NATS (%s) for subjects: %s", url.split("@")[-1], ", ".join(unique_subjects))
    nc = await nats.connect(
        servers=[url],
        connect_timeout=10,
        allow_reconnect=True,
        max_reconnect_attempts=3,
    )
    try:
        for subject in unique_subjects:
            await nc.subscribe(subject, cb=_make_handler(subject))
        try:
            await asyncio.wait_for(done_event.wait(), timeout=timeout_seconds)
        except TimeoutError:
            logger.warning("Timed out after %.1fs before filling all subject quotas.", timeout_seconds)
    finally:
        if nc.is_connected:
            try:
                await nc.drain()
            except Exception as exc:  # pragma: no cover - defensive shutdown
                logger.warning("Error while draining NATS connection: %s", exc)
        else:
            try:
                await nc.close()
            except Exception as exc:  # pragma: no cover - defensive shutdown
                logger.warning("Error while closing NATS connection: %s", exc)

    for subject, items in collected.items():
        if not items:
            logger.warning("No samples captured for %s", subject)
            continue
        filename = f"nats_{subject.replace('.', '_')}.json"
        saved = save_fixture(output_dir, filename, items)
        logger.info("Saved %d sample(s) to %s", len(items), saved)
        if subject == "marketorders.deduped":
            first = items[0]
            if isinstance(first, dict) and isinstance(first.get("Orders"), list) and first["Orders"]:
                sample_order = first["Orders"][0]
                if isinstance(sample_order, dict):
                    logger.info("Sample order summary: %s", summarize_market_order(sample_order))
            elif isinstance(first, dict):
                logger.info("Sample order summary: %s", summarize_market_order(first))

    return collected


def build_http_probe_app(
    secret: str,
    output_dir: Path,
    max_body_bytes: int = 5 * 1024 * 1024,
) -> FastAPI:
    """Create a minimal FastAPI capture app compatible with ``albiondata-client -i``."""
    if not secret:
        raise ValueError("secret must not be empty")
    if max_body_bytes <= 0:
        raise ValueError("max_body_bytes must be > 0")

    app = FastAPI(title="AODP HTTP Ingest Probe", docs_url=None, redoc_url=None, openapi_url=None)

    @app.post("/{secret_prefix}/{endpoint:path}")
    async def capture_ingest(secret_prefix: str, endpoint: str, request: Request) -> dict[str, str]:
        if not hmac.compare_digest(secret_prefix.encode("utf-8"), secret.encode("utf-8")):
            logger.warning("Rejected ingest probe request with invalid secret prefix.")
            raise HTTPException(status_code=403, detail="Forbidden")

        if endpoint not in ALLOWED_INGEST_ENDPOINTS:
            logger.warning("Rejected ingest probe request for unknown endpoint: %s", endpoint)
            raise HTTPException(status_code=404, detail="Unknown ingest endpoint")

        content_length_raw = request.headers.get("content-length")
        if content_length_raw is not None:
            try:
                content_length = int(content_length_raw)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail="Invalid Content-Length header") from exc
            if content_length < 0:
                raise HTTPException(status_code=400, detail="Invalid Content-Length header")
            if content_length > max_body_bytes:
                raise HTTPException(status_code=413, detail="Payload too large")

        chunks: list[bytes] = []
        total_bytes = 0
        async for chunk in request.stream():
            total_bytes += len(chunk)
            if total_bytes > max_body_bytes:
                raise HTTPException(status_code=413, detail="Payload too large")
            chunks.append(chunk)

        payload = decode_json_payload(b"".join(chunks))
        if payload is None:
            raise HTTPException(status_code=400, detail="Invalid JSON payload")

        saved_path = save_fixture(output_dir, f"http_{endpoint.replace('.', '_')}.json", payload)
        logger.info("Captured HTTP %s (%d bytes) -> %s", endpoint, total_bytes, saved_path)
        return {"status": "ok", "endpoint": endpoint, "saved": saved_path.name}

    return app


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Probe live AODP NATS streams or capture albiondata-client -i HTTP.")
    subparsers = parser.add_subparsers(dest="command", required=True)

    nats_parser = subparsers.add_parser("nats", help="Capture samples from public AODP NATS.")
    nats_parser.add_argument("--server", default="europe", help="Albion region: europe | west | east")
    nats_parser.add_argument("--url", default="", help="Optional explicit NATS URL override")
    nats_parser.add_argument(
        "--subjects",
        nargs="+",
        default=list(AODP_SUBJECTS),
        help="NATS subjects to subscribe to",
    )
    nats_parser.add_argument("--samples", type=int, default=3, help="Samples to capture per subject")
    nats_parser.add_argument("--timeout", type=float, default=60.0, help="Timeout in seconds")
    nats_parser.add_argument("--output", type=Path, default=Path("tests/fixtures"), help="Output directory")

    http_parser = subparsers.add_parser("http", help="Run local HTTP ingest capture server for -i.")
    http_parser.add_argument("--host", default="127.0.0.1", help="Bind host")
    http_parser.add_argument("--port", type=int, default=8080, help="Bind port")
    http_parser.add_argument("--secret", default="test-local-ingest-secret", help="Secret URL prefix")
    http_parser.add_argument("--output", type=Path, default=Path("tests/fixtures"), help="Output directory")
    http_parser.add_argument(
        "--max-body-bytes",
        type=int,
        default=5 * 1024 * 1024,
        help="Maximum allowed request body size in bytes",
    )

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for ``scripts/probe_aodp.py``."""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    args = _build_parser().parse_args(argv)

    if args.command == "nats":
        url = resolve_nats_url(server=args.server, explicit_url=args.url or None)
        asyncio.run(
            probe_nats(
                url=url,
                subjects=args.subjects,
                samples_per_subject=args.samples,
                timeout_seconds=args.timeout,
                output_dir=args.output,
            )
        )
        return 0

    if args.command == "http":
        import uvicorn

        app = build_http_probe_app(
            secret=args.secret,
            output_dir=args.output,
            max_body_bytes=args.max_body_bytes,
        )
        logger.info(
            "Listening on http://%s:%d/<SECRET> (saving to %s)",
            args.host,
            args.port,
            args.output,
        )
        uvicorn.run(app, host=args.host, port=args.port, access_log=False)
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
