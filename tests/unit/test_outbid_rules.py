import uuid
from datetime import UTC, datetime, timedelta

import pytest
from freezegun import freeze_time

from app.core.outbid_rules import (
    CompetitorOrderSnapshot,
    TrackedOrderSnapshot,
    evaluate_outbid,
)


def _tracked(**overrides: object) -> TrackedOrderSnapshot:
    defaults: dict[str, object] = {
        "id": uuid.uuid4(),
        "item_id": "T5_RELIC",
        "location_id": "0007",
        "quality": 2,
        "auction_type": "request",
        "my_price": 1000,
        "my_order_id": 111,
        "status": "active",
        "last_notified_price": None,
        "muted_until": None,
    }
    defaults.update(overrides)
    return TrackedOrderSnapshot(**defaults)  # type: ignore[arg-type]


def _competitor(**overrides: object) -> CompetitorOrderSnapshot:
    defaults: dict[str, object] = {
        "order_id": 222,
        "item_id": "T5_RELIC",
        "location_id": "0007",
        "quality": 2,
        "auction_type": "request",
        "unit_price": 1001,
        "amount": 1,
        "source": "aodp_nats",
    }
    defaults.update(overrides)
    return CompetitorOrderSnapshot(**defaults)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("price_delta", "expected_alert", "expected_diff"),
    [
        (-1, False, 0),
        (0, False, 0),
        (1, True, 1),
        (50, True, 50),
    ],
)
@pytest.mark.parametrize("source", ["aodp_nats", "my_client"])
def test_buy_order_price_boundaries_and_sources(
    price_delta: int, expected_alert: bool, expected_diff: int, source: str
) -> None:
    now = datetime(2026, 12, 21, 20, 0, tzinfo=UTC)
    tracked = _tracked(auction_type="request", my_price=1000)
    comp = _competitor(auction_type="request", unit_price=1000 + price_delta, amount=1, source=source)

    decision = evaluate_outbid(tracked, comp, now=now)
    assert decision.should_alert is expected_alert
    assert decision.diff == expected_diff


@pytest.mark.parametrize(
    ("price_delta", "expected_alert", "expected_diff"),
    [
        (1, False, 0),
        (0, False, 0),
        (-1, True, 1),
        (-25, True, 25),
    ],
)
@pytest.mark.parametrize("source", ["aodp_nats", "my_client"])
def test_sell_order_price_boundaries_and_sources(
    price_delta: int, expected_alert: bool, expected_diff: int, source: str
) -> None:
    now = datetime(2026, 12, 21, 20, 0, tzinfo=UTC)
    tracked = _tracked(auction_type="offer", my_price=1000)
    comp = _competitor(auction_type="offer", unit_price=1000 + price_delta, amount=1, source=source)

    decision = evaluate_outbid(tracked, comp, now=now)
    assert decision.should_alert is expected_alert
    assert decision.diff == expected_diff


@pytest.mark.parametrize("comp_quality", [1, 2, 3, 4, 5])
def test_quality_rules_buy_vs_sell(comp_quality: int) -> None:
    now = datetime(2026, 12, 21, 20, 0, tzinfo=UTC)
    my_quality = 3

    buy = _tracked(auction_type="request", quality=my_quality, my_price=1000)
    buy_comp = _competitor(auction_type="request", quality=comp_quality, unit_price=1001)
    assert evaluate_outbid(buy, buy_comp, now=now).should_alert is (comp_quality <= my_quality)

    sell = _tracked(auction_type="offer", quality=my_quality, my_price=1000)
    sell_comp = _competitor(auction_type="offer", quality=comp_quality, unit_price=999)
    assert evaluate_outbid(sell, sell_comp, now=now).should_alert is (comp_quality >= my_quality)


def test_own_order_excluded_and_mismatches_ignored() -> None:
    now = datetime(2026, 12, 21, 20, 0, tzinfo=UTC)
    tracked = _tracked(my_order_id=111)

    assert evaluate_outbid(tracked, _competitor(order_id=111), now=now).reason == "own_order"
    assert evaluate_outbid(tracked, _competitor(item_id="OTHER"), now=now).reason == "item_mismatch"
    assert evaluate_outbid(tracked, _competitor(location_id="1002"), now=now).reason == "location_mismatch"
    assert evaluate_outbid(tracked, _competitor(auction_type="offer"), now=now).reason == "auction_type_mismatch"
    assert evaluate_outbid(tracked, _competitor(amount=0), now=now).reason == "zero_amount"


def test_antispam_escalation_and_inactive_statuses() -> None:
    now = datetime(2026, 12, 21, 20, 0, tzinfo=UTC)

    buy_notified = _tracked(auction_type="request", my_price=1000, status="outbid", last_notified_price=1005)
    assert evaluate_outbid(buy_notified, _competitor(unit_price=1005), now=now).should_alert is False
    assert evaluate_outbid(buy_notified, _competitor(unit_price=1003), now=now).should_alert is False
    escalated_buy = evaluate_outbid(buy_notified, _competitor(unit_price=1006), now=now)
    assert escalated_buy.should_alert is True and escalated_buy.diff == 6

    sell_notified = _tracked(auction_type="offer", my_price=1000, status="outbid", last_notified_price=995)
    assert (
        evaluate_outbid(sell_notified, _competitor(auction_type="offer", unit_price=995), now=now).should_alert is False
    )
    assert (
        evaluate_outbid(sell_notified, _competitor(auction_type="offer", unit_price=998), now=now).should_alert is False
    )
    escalated_sell = evaluate_outbid(sell_notified, _competitor(auction_type="offer", unit_price=994), now=now)
    assert escalated_sell.should_alert is True and escalated_sell.diff == 6

    assert evaluate_outbid(_tracked(status="paused"), _competitor(), now=now).reason == "inactive_status"
    assert evaluate_outbid(_tracked(status="done"), _competitor(), now=now).reason == "inactive_status"
    assert evaluate_outbid(_tracked(status="ignored"), _competitor(), now=now).reason == "inactive_status"


def test_repeat_outbid_unique_competitors_and_team_own_orders() -> None:
    now = datetime(2026, 12, 21, 20, 0, tzinfo=UTC)

    # First competitor 222 at 1001 already seen.
    tracked = _tracked(
        auction_type="request",
        my_price=1000,
        status="outbid",
        outbid_count=1,
        last_notified_price=1001,
        seen_competitors=((222, 1001),),
    )

    # Identical repeat of same competitor_order_id + same price -> suppressed.
    dup = evaluate_outbid(tracked, _competitor(order_id=222, unit_price=1001), now=now)
    assert dup.should_alert is False and dup.reason == "already_notified"

    # Second distinct competitor at the SAME price (1001) -> MUST trigger repeat alert!
    second = evaluate_outbid(tracked, _competitor(order_id=333, unit_price=1001), now=now)
    assert second.should_alert is True and second.is_repeat is True and second.diff == 1

    # Existing competitor 222 moves MORE aggressively (1001 -> 1002) -> MUST trigger repeat alert!
    repriced = evaluate_outbid(tracked, _competitor(order_id=222, unit_price=1002), now=now)
    assert repriced.should_alert is True and repriced.is_repeat is True and repriced.diff == 2

    # Existing competitor 222 reverts/weakens (1005 -> 1002) -> MUST be suppressed (no oscillation)!
    tracked_high = _tracked(
        auction_type="request",
        my_price=1000,
        status="outbid",
        outbid_count=2,
        last_notified_price=1005,
        seen_competitors=((222, 1005),),
    )
    reverted_buy = evaluate_outbid(tracked_high, _competitor(order_id=222, unit_price=1002), now=now)
    assert reverted_buy.should_alert is False and reverted_buy.reason == "already_notified"

    # Same escalation-only rule for sell ("offer") orders: 995 -> 998 suppressed, 995 -> 994 triggers.
    sell_tracked = _tracked(
        auction_type="offer",
        my_price=1000,
        status="outbid",
        outbid_count=1,
        last_notified_price=995,
        seen_competitors=((222, 995),),
    )
    reverted_sell = evaluate_outbid(
        sell_tracked, _competitor(order_id=222, auction_type="offer", unit_price=998), now=now
    )
    assert reverted_sell.should_alert is False and reverted_sell.reason == "already_notified"
    escalated_sell = evaluate_outbid(
        sell_tracked, _competitor(order_id=222, auction_type="offer", unit_price=994), now=now
    )
    assert escalated_sell.should_alert is True and escalated_sell.is_repeat is True and escalated_sell.diff == 6

    # Team shared account order belonging to another tracked order -> ignored!
    team = evaluate_outbid(
        tracked,
        _competitor(order_id=444, unit_price=1050),
        now=now,
        own_order_ids=frozenset({444, 555}),
    )
    assert team.should_alert is False and team.reason == "own_order"


def test_muted_until_window_with_freezegun() -> None:
    with freeze_time("2026-12-21T20:00:00Z"):
        now = datetime.now(UTC)
        muted = _tracked(muted_until=now + timedelta(minutes=15))
        assert evaluate_outbid(muted, _competitor(), now=now).reason == "muted"

    with freeze_time("2026-12-21T20:16:00Z"):
        later = datetime.now(UTC)
        assert evaluate_outbid(muted, _competitor(), now=later).should_alert is True
