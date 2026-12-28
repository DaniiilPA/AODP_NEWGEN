"""Core Albion Online economic calculations (pure ``Decimal`` / integer silver)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal

from app.core.math_engine.types import (
    BmBucketEvaluation,
    BmFreshnessStatus,
    BmOrderLevel,
    BmQualityBucket,
    CityQuote,
    ComponentPriceQuote,
    IngredientNeed,
    MarketTaxConfig,
    PriceSourceKind,
)

ROYAL_CITY_IDS: tuple[str, ...] = ("0007", "1002", "2004", "3008", "4002")
SELL_CITY_IDS: tuple[str, ...] = ("0007", "1002", "2004", "3008", "4002", "3005", "5003")
BLACK_MARKET_ID: str = "3003"

OUTLIER_BUY_TO_SELL_RATIO: Decimal = Decimal("0.25")
SPREAD_AVERAGE_THRESHOLD: Decimal = Decimal("1.35")
NUTRITION_PER_ITEM_VALUE: Decimal = Decimal("0.1125")

_ONE = Decimal("1")
_HUNDRED = Decimal("100")
_TWO_DECIMALS = Decimal("0.01")


def round_silver(value: Decimal) -> int:
    """Round a ``Decimal`` silver value to nearest whole silver (``ROUND_HALF_UP``)."""
    return int(value.quantize(_ONE, rounding=ROUND_HALF_UP))


def apply_buy_order_fee(unit_price: int, tax: MarketTaxConfig) -> int:
    """Apply buy-order setup fee (e.g. +2.5%) to a raw buy-order unit price."""
    if unit_price <= 0:
        return 0
    fee_pct = tax.effective_buy_fee_pct
    if fee_pct == Decimal("0"):
        return unit_price
    return round_silver(Decimal(unit_price) * (_HUNDRED + fee_pct) / _HUNDRED)


def net_sell_revenue(gross_price: int, tax_pct: Decimal) -> int:
    """Compute net silver received after subtracting market/BM tax percentage."""
    if gross_price <= 0:
        return 0
    if tax_pct <= Decimal("0"):
        return gross_price
    if tax_pct >= _HUNDRED:
        return 0
    return max(0, round_silver(Decimal(gross_price) * (_HUNDRED - tax_pct) / _HUNDRED))


def calculate_roi_pct(profit: int, cost: int) -> Decimal | None:
    """Compute ROI percentage rounded to 2 decimal places, or ``None`` when ``cost <= 0``."""
    if cost <= 0:
        return None
    return (Decimal(profit) * _HUNDRED / Decimal(cost)).quantize(_TWO_DECIMALS, rounding=ROUND_HALF_UP)


def station_usage_fee(item_value: int, amount_crafted: int, fee_per_100_nutrition: int) -> int:
    """Compute crafting station silver usage fee using Albion's nutrition formula.

    Formula: ``item_value * 0.1125 * amount_crafted * (fee_per_100_nutrition / 100)``.
    """
    if item_value <= 0 or amount_crafted <= 0 or fee_per_100_nutrition <= 0:
        return 0
    total = (
        Decimal(item_value)
        * NUTRITION_PER_ITEM_VALUE
        * Decimal(amount_crafted)
        * Decimal(fee_per_100_nutrition)
        / _HUNDRED
    )
    return max(0, round_silver(total))


def _ensure_utc(dt: datetime) -> datetime:
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def _is_outlier_buy_quote(
    quote: CityQuote,
    outlier_ratio: Decimal,
    *,
    ref_sell: int | None,
    ref_buy: int | None,
    max_buy: int | None,
    has_inverted_book: bool,
) -> bool:
    if quote.buy_price_max is None or quote.buy_price_max <= 0:
        return True
    local_sell = quote.sell_price_min if (quote.sell_price_min is not None and quote.sell_price_min > 0) else None
    if local_sell is not None and ref_sell is not None and ref_sell > 0:
        sell_ref: int | None = min(local_sell, ref_sell)
    elif local_sell is not None:
        sell_ref = local_sell
    else:
        sell_ref = ref_sell
    if sell_ref is not None and sell_ref > 0 and Decimal(quote.buy_price_max) < outlier_ratio * Decimal(sell_ref):
        return True
    if sell_ref is None:
        # With >=3 cities lacking sell quotes, anchor to median ref_buy so a single buy spike
        # cannot disqualify all normal cities; with <3 cities fall back to max_buy to drop 1-silver trolls.
        no_sell_anchor = ref_buy if ref_buy is not None else max_buy
        if (
            no_sell_anchor is not None
            and no_sell_anchor > 0
            and Decimal(quote.buy_price_max) < outlier_ratio * Decimal(no_sell_anchor)
        ):
            return True
        return False
    # When sell quotes exist, only cross-check against buy orders if sell_ref is below a robust buy
    # reference: median buy for >=3 cities, or max_buy for <3 cities ONLY when an inverted book exists
    # and this city does not itself have a tight, healthy two-sided book (buy <= local_sell <= 1.35 * buy).
    has_tight_healthy_local_book = (
        local_sell is not None
        and quote.buy_price_max <= local_sell
        and Decimal(local_sell) <= SPREAD_AVERAGE_THRESHOLD * Decimal(quote.buy_price_max)
    )
    if ref_buy is not None:
        buy_anchor: int | None = ref_buy
    elif has_inverted_book and not has_tight_healthy_local_book:
        buy_anchor = max_buy
    else:
        buy_anchor = None
    if (
        buy_anchor is not None
        and buy_anchor > 0
        and sell_ref < buy_anchor
        and Decimal(quote.buy_price_max) < outlier_ratio * Decimal(buy_anchor)
    ):
        return True
    return False


def _quote_source_kind(quotes: Sequence[CityQuote]) -> PriceSourceKind:
    if any(q.source == "market_orders" for q in quotes):
        return "postgres"
    return "aodp_snapshot"


def resolve_objective_buy_price(
    item_id: str,
    city_quotes: Sequence[CityQuote],
    tax: MarketTaxConfig,
    *,
    outlier_ratio: Decimal = OUTLIER_BUY_TO_SELL_RATIO,
    spread_threshold: Decimal = SPREAD_AVERAGE_THRESHOLD,
) -> ComponentPriceQuote:
    """Aggregate royal-city buy-order quotes into one objective procurement price.

    Rules:
    - Drop quotes with ``buy_price_max <= 0``.
    - Filter garbage/outlier buy orders where ``buy_price_max < outlier_ratio * sell_price_min``.
      If *all* quotes are outliers or missing, emit ``needs_input`` (never fabricate zero).
    - When ``max / min <= spread_threshold`` (default ``1.35``): use the average objective
      price across valid cities.
    - When ``max / min > spread_threshold`` (rare items): use the best (lowest valid)
      objective price with its city label.
    """
    positive = [q for q in city_quotes if q.buy_price_max is not None and q.buy_price_max > 0]
    if not positive:
        return ComponentPriceQuote(
            item_id=item_id,
            unit_price=None,
            effective_buy_price=None,
            source="needs_input",
            strategy="needs_input",
            is_missing=True,
            note="no_buy_quotes",
        )

    positive_sells = sorted(
        q.sell_price_min for q in city_quotes if q.sell_price_min is not None and q.sell_price_min > 0
    )
    if len(positive_sells) >= 3:
        mid = len(positive_sells) // 2
        ref_sell: int | None = (
            positive_sells[mid]
            if len(positive_sells) % 2 == 1
            else (positive_sells[mid - 1] + positive_sells[mid]) // 2
        )
    elif positive_sells:
        ref_sell = positive_sells[0]
    else:
        ref_sell = None
    positive_buys = sorted(q.buy_price_max for q in positive if q.buy_price_max is not None)
    max_buy = positive_buys[-1]
    if len(positive_buys) >= 3:
        bmid = len(positive_buys) // 2
        ref_buy: int | None = (
            positive_buys[bmid] if len(positive_buys) % 2 == 1 else (positive_buys[bmid - 1] + positive_buys[bmid]) // 2
        )
    else:
        ref_buy = None
    has_inverted_book = any(
        q.sell_price_min is not None and q.buy_price_max is not None and 0 < q.sell_price_min < q.buy_price_max
        for q in positive
    )
    valid = [
        q
        for q in positive
        if not _is_outlier_buy_quote(
            q,
            outlier_ratio,
            ref_sell=ref_sell,
            ref_buy=ref_buy,
            max_buy=max_buy,
            has_inverted_book=has_inverted_book,
        )
    ]
    dropped = len(positive) - len(valid)
    if not valid:
        return ComponentPriceQuote(
            item_id=item_id,
            unit_price=None,
            effective_buy_price=None,
            source="needs_input",
            strategy="needs_input",
            valid_city_count=0,
            outlier_cities_dropped=dropped,
            is_missing=True,
            note="all_quotes_outliers",
        )

    prices = [q.buy_price_max for q in valid if q.buy_price_max is not None]
    min_price = min(prices)
    max_price = max(prices)
    raw_spread = Decimal(max_price) / Decimal(min_price)
    spread = raw_spread.quantize(_TWO_DECIMALS, rounding=ROUND_HALF_UP)

    if len(valid) == 1:
        only = valid[0]
        raw_price = only.buy_price_max or 0
        src: PriceSourceKind = "postgres" if only.source == "market_orders" else "aodp_snapshot"
        return ComponentPriceQuote(
            item_id=item_id,
            unit_price=raw_price,
            effective_buy_price=apply_buy_order_fee(raw_price, tax),
            source=src,
            strategy="best",
            location_id=only.location_id,
            location_name=only.location_name,
            valid_city_count=1,
            outlier_cities_dropped=dropped,
            spread_ratio=spread,
            observed_at=only.observed_at,
            is_missing=False,
        )

    if raw_spread <= spread_threshold:
        avg_price = round_silver(Decimal(sum(prices)) / Decimal(len(prices)))
        latest_obs = max((_ensure_utc(q.observed_at) for q in valid if q.observed_at is not None), default=None)
        src_kind: PriceSourceKind = _quote_source_kind(valid)
        return ComponentPriceQuote(
            item_id=item_id,
            unit_price=avg_price,
            effective_buy_price=apply_buy_order_fee(avg_price, tax),
            source=src_kind,
            strategy="average",
            location_id=None,
            location_name=f"Avg ({len(valid)} cities)",
            valid_city_count=len(valid),
            outlier_cities_dropped=dropped,
            spread_ratio=spread,
            observed_at=latest_obs,
            is_missing=False,
        )

    # Wide spread (> 1.35x): pick the cheapest valid objective city for procurement.
    best = min(
        valid,
        key=lambda q: (
            q.buy_price_max or 0,
            -(_ensure_utc(q.observed_at).timestamp() if q.observed_at is not None else 0.0),
            q.location_id,
        ),
    )
    best_price = best.buy_price_max or 0
    best_src: PriceSourceKind = "postgres" if best.source == "market_orders" else "aodp_snapshot"
    return ComponentPriceQuote(
        item_id=item_id,
        unit_price=best_price,
        effective_buy_price=apply_buy_order_fee(best_price, tax),
        source=best_src,
        strategy="best",
        location_id=best.location_id,
        location_name=best.location_name,
        valid_city_count=len(valid),
        outlier_cities_dropped=dropped,
        spread_ratio=spread,
        observed_at=best.observed_at,
        is_missing=False,
    )


def effective_recipe_cost(
    ingredients: Sequence[IngredientNeed],
    prices: Mapping[str, ComponentPriceQuote],
    rrr_pct: Decimal,
    *,
    unit_cost_overrides: Mapping[str, int] | None = None,
) -> tuple[int | None, tuple[str, ...]]:
    """Compute effective silver cost of recipe ingredients with RRR applied only to returnable items."""
    if rrr_pct < Decimal("0") or rrr_pct >= _HUNDRED:
        raise ValueError("rrr_pct must be in [0, 100).")

    return_multiplier = (_HUNDRED - rrr_pct) / _HUNDRED
    total = Decimal("0")
    missing: list[str] = []

    for ing in ingredients:
        if ing.count <= 0:
            continue
        unit_cost: int | None = None
        if unit_cost_overrides is not None and ing.item_id in unit_cost_overrides:
            unit_cost = unit_cost_overrides[ing.item_id]
        else:
            quote = prices.get(ing.item_id)
            if quote is not None and not quote.is_missing and quote.effective_buy_price is not None:
                unit_cost = quote.effective_buy_price

        if unit_cost is None or unit_cost <= 0:
            if ing.item_id not in missing:
                missing.append(ing.item_id)
            continue

        mult = return_multiplier if ing.returnable else _ONE
        total += Decimal(unit_cost) * Decimal(ing.count) * mult

    if missing:
        return None, tuple(missing)
    return round_silver(total), ()


def _quality_matches_bucket(quality: int, bucket: BmQualityBucket) -> bool:
    if bucket == "q1_q2":
        return quality in (1, 2)
    return quality in (3, 4)


def evaluate_bm_fast_sell_bucket(
    bucket: BmQualityBucket,
    orders: Sequence[tuple[int, int, int]],
    unit_cost: int | None,
    tax: MarketTaxConfig,
) -> BmBucketEvaluation:
    """Evaluate Black Market fast-sell orderbook depth for one quality bucket (``q1_q2`` or ``q3_q4``).

    ``orders`` is a sequence of ``(unit_price, amount, quality)`` tuples representing live
    Black Market buy (``request``) orders.
    """
    filtered = [
        (price, amount, quality)
        for price, amount, quality in orders
        if price > 0 and amount > 0 and _quality_matches_bucket(quality, bucket)
    ]
    filtered.sort(key=lambda row: (-row[0], row[2]))

    if not filtered:
        return BmBucketEvaluation(
            bucket=bucket,
            best_buy_price=None,
            profitable_qty=0,
            total_buy_qty=0,
            total_net_revenue=0,
            total_cost=0,
            total_profit=0,
            avg_unit_profit=None,
            roi_pct=None,
            levels=(),
        )

    bm_tax = tax.effective_bm_fast_sell_tax_pct
    best_buy = filtered[0][0]
    total_buy_qty = sum(amount for _, amount, _ in filtered)

    if unit_cost is None or unit_cost <= 0:
        preview_levels = tuple(
            BmOrderLevel(
                unit_price=price,
                amount=amount,
                quality=quality,
                net_unit_revenue=net_sell_revenue(price, bm_tax),
                unit_profit=0,
                level_profit=0,
            )
            for price, amount, quality in filtered
        )
        return BmBucketEvaluation(
            bucket=bucket,
            best_buy_price=best_buy,
            profitable_qty=0,
            total_buy_qty=total_buy_qty,
            total_net_revenue=0,
            total_cost=0,
            total_profit=0,
            avg_unit_profit=None,
            roi_pct=None,
            levels=preview_levels,
        )

    q_low = 1 if bucket == "q1_q2" else 3
    q_high = 2 if bucket == "q1_q2" else 4
    profitable_levels: list[BmOrderLevel] = []
    profitable_qty = 0
    q_low_profitable_qty = 0
    q_high_profitable_qty = 0
    total_net_revenue = 0
    total_cost = 0
    total_profit = 0

    for price, amount, quality in filtered:
        net_rev = net_sell_revenue(price, bm_tax)
        u_profit = net_rev - unit_cost
        if u_profit <= 0:
            continue
        lvl_profit = u_profit * amount
        profitable_levels.append(
            BmOrderLevel(
                unit_price=price,
                amount=amount,
                quality=quality,
                net_unit_revenue=net_rev,
                unit_profit=u_profit,
                level_profit=lvl_profit,
            )
        )
        profitable_qty += amount
        if quality == q_low:
            q_low_profitable_qty += amount
        elif quality == q_high:
            q_high_profitable_qty += amount
        total_net_revenue += net_rev * amount
        total_cost += unit_cost * amount
        total_profit += lvl_profit

    avg_profit = round_silver(Decimal(total_profit) / Decimal(profitable_qty)) if profitable_qty > 0 else None
    roi = calculate_roi_pct(total_profit, total_cost) if profitable_qty > 0 else None

    return BmBucketEvaluation(
        bucket=bucket,
        best_buy_price=best_buy,
        profitable_qty=profitable_qty,
        total_buy_qty=total_buy_qty,
        total_net_revenue=total_net_revenue,
        total_cost=total_cost,
        total_profit=total_profit,
        avg_unit_profit=avg_profit,
        roi_pct=roi,
        levels=tuple(profitable_levels),
        q_low_profitable_qty=q_low_profitable_qty,
        q_high_profitable_qty=q_high_profitable_qty,
    )


def classify_bm_freshness(
    latest_my_client_at: datetime | None,
    latest_any_at: datetime | None,
    now: datetime,
    *,
    fresh_minutes: int = 15,
    warn_minutes: int = 45,
) -> tuple[BmFreshnessStatus, int | None]:
    """Classify Black Market orderbook freshness against the 30-45 min craft+transport cycle.

    Only ``my_client`` scans can be ``fresh`` (<= 15m), ``warn`` (15-45m), or ``stale`` (> 45m).
    Public NATS or missing data is always ``unverified``.
    """
    now_utc = _ensure_utc(now)
    if latest_my_client_at is None:
        if latest_any_at is None:
            return "unverified", None
        age = max(0, int((now_utc - _ensure_utc(latest_any_at)).total_seconds() // 60))
        return "unverified", age

    age = max(0, int((now_utc - _ensure_utc(latest_my_client_at)).total_seconds() // 60))
    if age <= fresh_minutes:
        return "fresh", age
    if age <= warn_minutes:
        return "warn", age
    return "stale", age
