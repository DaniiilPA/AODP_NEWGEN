"""Lightweight worker heartbeat file helper for Docker HEALTHCHECK probes."""

from __future__ import annotations

import logging
import tempfile
from pathlib import Path

logger = logging.getLogger(__name__)

DEFAULT_HEARTBEAT_PATH = Path(tempfile.gettempdir()) / "healthy"


def touch_heartbeat(path: Path = DEFAULT_HEARTBEAT_PATH) -> None:
    """Update the mtime of ``path`` so container healthchecks confirm event-loop liveness."""
    try:
        path.touch(exist_ok=True)
    except OSError as exc:
        logger.debug("Failed updating heartbeat file %s: %s", path, exc)
