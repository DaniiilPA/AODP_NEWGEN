"""Pure outbid detection rules for ``order-watcher``.

This module lives in ``app/core/`` and performs zero I/O, DB, or network operations.

Domain rules (from ``GEMINI.md`` & ``ARCHITECTURE.md``):
- Trigger on **ANY** price undercut ``>= 1`` silver.
- Competitor quantity does **NOT** suppress alerts (any ``amount >= 1`` triggers).
- Exclude the user's own order when ``my_order_id`` is known.
- Buy (``request``): competitor ``quality <= tracked.quality`` and ``unit_price > my_price``.
- Sell (``offer``): competitor ``quality >= tracked.quality`` and ``unit_price < my_price``.
- Antispam: suppress repeat alerts at the same or less aggressive competitor price;
  re-alert on any further escalation (``> last_notified_price`` for buy, ``< last_notified_price``
  for sell). Respect ``muted_until`` and ignore ``paused`` / ``done`` orders.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

AuctionType = Literal["request", "offer"]
TrackedStatus = Literal["active", "outbid", "paused", "done"]
MarketSource = Literal["aodp_nats", "my_client"]


@dataclass(frozen=True, slots=True)
class TrackedOrderSnapshot:
    """Immutable in-memory representation of a user's tracked order."""

    id: uuid.UUID
    item_id: str
    location_id: str
    quality: int
    auction_type: AuctionType
    my_price: int
    my_order_id: int | None
    status: TrackedStatus
    last_notified_price: int | None
    muted_until: datetime | None


@dataclass(frozen=True, slots=True)
class CompetitorOrderSnapshot:
    """Immutable incoming market order snapshot evaluated against tracked orders."""

    order_id: int
    item_id: str
    location_id: str
    quality: int
    auction_type: AuctionType
    unit_price: int
    amount: int
    source: MarketSource


@dataclass(frozen=True, slots=True)
class OutbidDecision:
    """Result of evaluating one competitor order against one tracked order."""

    should_alert: bool
    reason: str
    diff: int = 0


def evaluate_outbid(
    tracked: TrackedOrderSnapshot,
    competitor: CompetitorOrderSnapshot,
    *,
    now: datetime,
) -> OutbidDecision:
    """Evaluate whether ``competitor`` triggers an outbid alert for ``tracked``."""
    if tracked.status not in ("active", "outbid"):
        return OutbidDecision(should_alert=False, reason="inactive_status")

    if tracked.muted_until is not None and now < tracked.muted_until:
        return OutbidDecision(should_alert=False, reason="muted")

    if tracked.item_id != competitor.item_id:
        return OutbidDecision(should_alert=False, reason="item_mismatch")

    if tracked.location_id != competitor.location_id:
        return OutbidDecision(should_alert=False, reason="location_mismatch")

    if tracked.auction_type != competitor.auction_type:
        return OutbidDecision(should_alert=False, reason="auction_type_mismatch")

    if tracked.my_order_id is not None and competitor.order_id == tracked.my_order_id:
        return OutbidDecision(should_alert=False, reason="own_order")

    if competitor.amount < 1:
        return OutbidDecision(should_alert=False, reason="zero_amount")

    if tracked.auction_type == "request":
        if competitor.quality > tracked.quality:
            return OutbidDecision(should_alert=False, reason="quality_mismatch")
        diff = competitor.unit_price - tracked.my_price
        if diff < 1:
            return OutbidDecision(should_alert=False, reason="not_outbid")
        if tracked.last_notified_price is not None and competitor.unit_price <= tracked.last_notified_price:
            return OutbidDecision(should_alert=False, reason="already_notified")
        return OutbidDecision(should_alert=True, reason="outbid_buy", diff=diff)

    # Sell order ("offer")
    if competitor.quality < tracked.quality:
        return OutbidDecision(should_alert=False, reason="quality_mismatch")
    diff = tracked.my_price - competitor.unit_price
    if diff < 1:
        return OutbidDecision(should_alert=False, reason="not_outbid")
    if tracked.last_notified_price is not None and competitor.unit_price >= tracked.last_notified_price:
        return OutbidDecision(should_alert=False, reason="already_notified")
    return OutbidDecision(should_alert=True, reason="outbid_sell", diff=diff)
