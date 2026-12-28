"""Business use-cases for Math Engine: PriceResolver, BM Capes, Cooking, Enchanting, and Craft Run."""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from app.core.catalog_parser import parse_item_metadata, parse_item_search_query
from app.core.config import settings
from app.core.exceptions import NotFoundError, ValidationError
from app.core.math_engine.capes import (
    ALL_CAPE_FACTIONS,
    CAPE_FACTIONS_BY_KEY,
    CapeFactionSpec,
    aggregate_craft_run_shopping,
    evaluate_faction_cape_chain,
    evaluate_run_item_drift,
    faction_cape_item_id,
    required_cape_component_ids,
)
from app.core.math_engine.cooking import (
    CHOPPED_FISH_ITEM_ID,
    FISH_FILLET_TABLE,
    SAUCE_SPECS,
    SEAWEED_ITEM_ID,
    evaluate_cooking_recipe,
    evaluate_fillet_sources,
    evaluate_sauces,
)
from app.core.math_engine.economics import (
    BLACK_MARKET_ID,
    ROYAL_CITY_IDS,
    SELL_CITY_IDS,
    apply_buy_order_fee,
    classify_bm_freshness,
    evaluate_bm_fast_sell_bucket,
    net_sell_revenue,
    resolve_objective_buy_price,
    station_usage_fee,
)
from app.core.math_engine.enchanting import (
    ENCHANT_SLOT_COUNTS,
    detect_enchant_slot,
    enchant_material_item_id,
    evaluate_enchanting,
)
from app.core.math_engine.types import (
    BmBucketEvaluation,
    BmQualityBucket,
    CityQuote,
    ComponentPriceQuote,
    CraftRecipeSpec,
    MarketTaxConfig,
    PriceSourceKind,
)
from app.core.normalization import normalize_location_id
from app.db.models.catalog import Item
from app.db.models.math import CraftRunItem, PriceOverride
from app.infra.aodp_rest_client import AODP_LOCATION_ID_TO_NAME, AodpPartialFetchError, AodpPriceFetcherProtocol
from app.repositories.catalog_repo import CatalogRepository
from app.repositories.market_repo import BmOrderbookRow, MarketRepository
from app.repositories.math_repo import AodpSnapshotWrite, MathRepository
from app.repositories.tracking_repo import TrackingRepository
from app.schemas.math import (
    BmBucketDTO,
    BmOrderLevelDTO,
    CapeBmRowDTO,
    CapesBmResponse,
    ComponentQuoteDTO,
    CookingDishRowDTO,
    CookingResponse,
    CraftRunItemCreate,
    CraftRunItemResponse,
    CraftRunItemUpdate,
    CraftRunResponse,
    EnchantMyBuyOrderDTO,
    EnchantResponse,
    EnchantStepDTO,
    FilletAnalysisDTO,
    FilletSourceOptionDTO,
    IngredientBreakdownDTO,
    MathItemSearchHit,
    PriceOverrideResponse,
    PriceOverrideUpsert,
    RefreshAodpRequest,
    RefreshAodpResponse,
    RunDriftDTO,
    SauceEvaluationDTO,
    ScanChecklistItemDTO,
    ShoppingEntryDTO,
)

_PINNED_COOKING_BASES: tuple[str, ...] = (
    "T7_MEAL_OMELETTE_AVALON",
    "T7_MEAL_OMELETTE",
    "T8_MEAL_STEW",
)
_COOLDOWN_MAX_ENTRIES = 2000
_INFLIGHT_STALE_SECONDS = 120
_BM_SCAN_COHERENCE_WINDOW = timedelta(minutes=5)


def _filter_bm_orders_for_scan(
    bm_orders: Sequence[BmOrderbookRow],
) -> tuple[list[BmOrderbookRow], datetime | None, datetime | None]:
    """Exclude stale ghost orders outside the latest ``my_client`` BM scan window.

    Prevents an unpruned multi-hour ``aodp_nats`` Q2/Q4 order from inflating profit under a
    ``fresh`` badge when the player just scanned the cape on the Black Market.
    """
    if not bm_orders:
        return [], None, None
    latest_my = max((o.updated_at for o in bm_orders if o.source == "my_client"), default=None)
    latest_any = max((o.updated_at for o in bm_orders), default=None)
    if latest_my is None:
        return list(bm_orders), None, latest_any
    scan_floor = latest_my - _BM_SCAN_COHERENCE_WINDOW
    coherent = [o for o in bm_orders if o.updated_at >= scan_floor]
    return coherent, latest_my, latest_any


class AodpCooldownTracker:
    """Bounded in-memory tracker remembering recent and in-flight AODP REST attempts per item."""

    def __init__(self, max_entries: int = _COOLDOWN_MAX_ENTRIES) -> None:
        self._max_entries = max_entries
        self._attempts: dict[str, datetime] = {}
        self._inflight: dict[str, datetime] = {}

    def get(self, item_id: str) -> datetime | None:
        return self._attempts.get(item_id)

    def _prune_stale_inflight(self, now: datetime) -> None:
        stale_before = now - timedelta(seconds=_INFLIGHT_STALE_SECONDS)
        stale_keys = [k for k, started in self._inflight.items() if started <= stale_before]
        for key in stale_keys:
            self._inflight.pop(key, None)

    def is_inflight(self, item_id: str, *, now: datetime) -> bool:
        self._prune_stale_inflight(now)
        return item_id in self._inflight

    def claim_inflight(
        self,
        item_ids: Sequence[str],
        *,
        db_last_fetches: Mapping[str, datetime],
        now: datetime,
        cooldown_seconds: int,
        force: bool = False,
    ) -> tuple[list[str], int]:
        """Atomically select items eligible for AODP fetch and mark them in-flight."""
        self._prune_stale_inflight(now)
        cutoff = now - timedelta(seconds=cooldown_seconds)
        to_fetch: list[str] = []
        skipped = 0
        for item_id in item_ids:
            if item_id in self._inflight:
                skipped += 1
                continue
            if not force and cooldown_seconds > 0:
                last_db = db_last_fetches.get(item_id)
                last_mem = self._attempts.get(item_id)
                latest = max((dt for dt in (last_db, last_mem) if dt is not None), default=None)
                if latest is not None and latest > cutoff:
                    skipped += 1
                    continue
            self._inflight[item_id] = now
            to_fetch.append(item_id)
        return to_fetch, skipped

    def release_inflight(self, item_ids: Sequence[str]) -> None:
        for item_id in item_ids:
            self._inflight.pop(item_id, None)

    def mark(self, item_ids: Sequence[str], ts: datetime) -> None:
        for item_id in item_ids:
            self._attempts[item_id] = ts
        if len(self._attempts) > self._max_entries:
            oldest_keys = sorted(self._attempts, key=lambda k: self._attempts[k])[
                : len(self._attempts) - self._max_entries
            ]
            for key in oldest_keys:
                self._attempts.pop(key, None)


def _city_name(location_id: str) -> str:
    return AODP_LOCATION_ID_TO_NAME.get(location_id, location_id)


def _to_bucket_dto(ev: BmBucketEvaluation) -> BmBucketDTO:
    return BmBucketDTO(
        bucket=ev.bucket,
        best_buy_price=ev.best_buy_price,
        profitable_qty=ev.profitable_qty,
        q_low_profitable_qty=ev.q_low_profitable_qty,
        q_high_profitable_qty=ev.q_high_profitable_qty,
        total_buy_qty=ev.total_buy_qty,
        total_net_revenue=ev.total_net_revenue,
        total_cost=ev.total_cost,
        total_profit=ev.total_profit,
        avg_unit_profit=ev.avg_unit_profit,
        roi_pct=ev.roi_pct,
        levels=[
            BmOrderLevelDTO(
                unit_price=lvl.unit_price,
                amount=lvl.amount,
                quality=lvl.quality,
                net_unit_revenue=lvl.net_unit_revenue,
                unit_profit=lvl.unit_profit,
                level_profit=lvl.level_profit,
            )
            for lvl in ev.levels
        ],
    )


def _to_quote_dto(quote: ComponentPriceQuote, catalog: Mapping[str, Item]) -> ComponentQuoteDTO:
    item = catalog.get(quote.item_id)
    return ComponentQuoteDTO(
        item_id=quote.item_id,
        display_name_ru=item.name_ru if item is not None else None,
        display_name_en=item.name_en if item is not None else None,
        unit_price=quote.unit_price,
        effective_buy_price=quote.effective_buy_price,
        source=quote.source,
        strategy=quote.strategy,
        location_id=quote.location_id,
        location_name=quote.location_name,
        valid_city_count=quote.valid_city_count,
        outlier_cities_dropped=quote.outlier_cities_dropped,
        spread_ratio=quote.spread_ratio,
        observed_at=quote.observed_at,
        is_missing=quote.is_missing,
        note=quote.note,
    )


def _build_scan_checklist(
    quotes: Mapping[str, ComponentPriceQuote],
    catalog: Mapping[str, Item],
    *,
    only_items: Sequence[str] | None = None,
) -> list[ScanChecklistItemDTO]:
    item_ids = sorted(set(only_items)) if only_items is not None else sorted(quotes)
    checklist: list[ScanChecklistItemDTO] = []
    for item_id in item_ids:
        quote = quotes.get(item_id)
        if quote is None or not quote.is_missing:
            continue
        item = catalog.get(item_id)
        checklist.append(
            ScanChecklistItemDTO(
                item_id=item_id,
                display_name_ru=item.name_ru if item is not None else None,
                display_name_en=item.name_en if item is not None else None,
                reason=quote.note or "no_buy_quotes",
                outlier_cities_dropped=quote.outlier_cities_dropped,
            )
        )
    return checklist


class MathService:
    """Orchestrates 3-tier price resolution, BM capes, cooking, enchanting, and craft runs."""

    def __init__(
        self,
        *,
        market_repo: MarketRepository,
        math_repo: MathRepository,
        catalog_repo: CatalogRepository,
        tracking_repo: TrackingRepository,
        aodp_client: AodpPriceFetcherProtocol | None = None,
        cooldown_tracker: AodpCooldownTracker | None = None,
    ) -> None:
        self._market_repo = market_repo
        self._math_repo = math_repo
        self._catalog_repo = catalog_repo
        self._tracking_repo = tracking_repo
        self._aodp_client = aodp_client
        self._cooldown_tracker = cooldown_tracker or AodpCooldownTracker()

    # --- 3-Tier PriceResolver Cascade ---

    async def resolve_component_prices(
        self,
        item_ids: Sequence[str],
        *,
        tax: MarketTaxConfig,
        now: datetime | None = None,
        use_my_buy_orders: bool = False,
        stale_hours: int | None = None,
    ) -> dict[str, ComponentPriceQuote]:
        """Resolve component procurement prices via 3-tier cascade.

        0. Manual ``price_overrides`` (and optional active ``tracked_orders`` BUY).
        1. PostgreSQL ``market_orders`` across 5 royal cities (``<= stale_hours``).
        2. Isolated ``aodp_price_snapshots`` across 5 royal cities (``<= stale_hours``).
        3. ``needs_input`` (never fabricates fake zero).
        """
        ts = now or datetime.now(UTC)
        max_age = stale_hours if stale_hours is not None else settings.MATH_COMPONENT_STALE_HOURS
        unique_items = sorted({item.strip() for item in item_ids if item.strip()})
        if not unique_items:
            return {}

        resolved: dict[str, ComponentPriceQuote] = {}

        # Tier 0a: Manual overrides (global location_id == "" wins over city-specific)
        override_rows = await self._math_repo.get_overrides_for_items(unique_items)
        overrides_by_item: dict[str, list[PriceOverride]] = {}
        for row in override_rows:
            overrides_by_item.setdefault(row.item_id, []).append(row)

        for item_id, rows in overrides_by_item.items():
            global_row = next((r for r in rows if r.location_id == ""), None)
            chosen = global_row if global_row is not None else min(rows, key=lambda r: (r.unit_price, r.location_id))
            resolved[item_id] = ComponentPriceQuote(
                item_id=item_id,
                unit_price=chosen.unit_price,
                effective_buy_price=apply_buy_order_fee(chosen.unit_price, tax),
                source="override",
                strategy="override",
                location_id=chosen.location_id or None,
                location_name=_city_name(chosen.location_id) if chosen.location_id else "Manual Override",
                valid_city_count=1,
                observed_at=chosen.updated_at,
                is_missing=False,
                note=chosen.note,
            )

        # Tier 0b: Optional active team BUY orders from tracked_orders
        if use_my_buy_orders:
            remaining_for_tracked = [i for i in unique_items if i not in resolved]
            if remaining_for_tracked:
                active_tracked = await self._tracking_repo.list_active_for_cache()
                my_buy_by_item: dict[str, tuple[int, str, datetime]] = {}
                remaining_set = set(remaining_for_tracked)
                for tr in active_tracked:
                    if tr.auction_type != "request" or tr.quality != 1 or tr.item_id not in remaining_set:
                        continue
                    prev = my_buy_by_item.get(tr.item_id)
                    if prev is None or tr.my_price > prev[0]:
                        my_buy_by_item[tr.item_id] = (tr.my_price, tr.location_id, tr.updated_at)
                for item_id, (my_price, loc_id, upd_at) in my_buy_by_item.items():
                    resolved[item_id] = ComponentPriceQuote(
                        item_id=item_id,
                        unit_price=my_price,
                        effective_buy_price=apply_buy_order_fee(my_price, tax),
                        source="my_buy_order",
                        strategy="my_buy_order",
                        location_id=loc_id,
                        location_name=f"My BUY ({_city_name(loc_id)})",
                        valid_city_count=1,
                        observed_at=upd_at,
                        is_missing=False,
                    )

        # Tier 1: PostgreSQL market_orders across 5 royal cities
        remaining_pg = [i for i in unique_items if i not in resolved]
        pg_quotes_missing: list[str] = []
        pg_fallback_notes: dict[str, ComponentPriceQuote] = {}
        if remaining_pg:
            pg_book = await self._market_repo.get_top_of_book_batch(
                item_ids=remaining_pg,
                location_ids=ROYAL_CITY_IDS,
                now=ts,
                max_age_hours=max_age,
                quality=1,
            )
            for item_id in remaining_pg:
                city_quotes: list[CityQuote] = []
                for loc_id in ROYAL_CITY_IDS:
                    pg_row = pg_book.get((item_id, loc_id))
                    if pg_row is None:
                        continue
                    city_quotes.append(
                        CityQuote(
                            location_id=loc_id,
                            location_name=_city_name(loc_id),
                            buy_price_max=pg_row.buy_price_max,
                            sell_price_min=pg_row.sell_price_min,
                            observed_at=pg_row.buy_updated_at or pg_row.latest_updated_at,
                            source="market_orders",
                        )
                    )
                quote = resolve_objective_buy_price(item_id, city_quotes, tax)
                if not quote.is_missing:
                    resolved[item_id] = quote
                else:
                    pg_quotes_missing.append(item_id)
                    pg_fallback_notes[item_id] = quote

        # Tier 2: Isolated aodp_price_snapshots across 5 royal cities (never mixed into market_orders)
        # Validate actual AODP quote observation timestamps (buy_price_max_at / sell_price_min_at),
        # NOT fetched_at (which is only for cooldown tracking).
        if pg_quotes_missing:
            quote_cutoff = ts - timedelta(hours=max_age)
            snapshots = await self._math_repo.get_aodp_snapshots(
                item_ids=pg_quotes_missing,
                location_ids=ROYAL_CITY_IDS,
                now=ts,
                max_age_hours=max_age,
                quality=1,
            )
            for item_id in pg_quotes_missing:
                snap_quotes: list[CityQuote] = []
                for loc_id in ROYAL_CITY_IDS:
                    snap = snapshots.get((item_id, loc_id))
                    if snap is None:
                        continue
                    fresh_buy = (
                        snap.buy_price_max
                        if (
                            snap.buy_price_max is not None
                            and snap.buy_price_max > 0
                            and snap.buy_price_max_at is not None
                            and snap.buy_price_max_at >= quote_cutoff
                        )
                        else None
                    )
                    fresh_sell = (
                        snap.sell_price_min
                        if (
                            snap.sell_price_min is not None
                            and snap.sell_price_min > 0
                            and snap.sell_price_min_at is not None
                            and snap.sell_price_min_at >= quote_cutoff
                        )
                        else None
                    )
                    if fresh_buy is None and fresh_sell is None:
                        continue
                    snap_quotes.append(
                        CityQuote(
                            location_id=loc_id,
                            location_name=_city_name(loc_id),
                            buy_price_max=fresh_buy,
                            sell_price_min=fresh_sell,
                            observed_at=snap.buy_price_max_at if fresh_buy is not None else snap.sell_price_min_at,
                            source="aodp_snapshot",
                        )
                    )
                snap_quote = resolve_objective_buy_price(item_id, snap_quotes, tax)
                if not snap_quote.is_missing:
                    resolved[item_id] = snap_quote
                else:
                    # Prefer outlier diagnostic if either Postgres or AODP dropped outliers
                    pg_q = pg_fallback_notes[item_id]
                    if snap_quote.outlier_cities_dropped > pg_q.outlier_cities_dropped:
                        resolved[item_id] = snap_quote
                    else:
                        resolved[item_id] = pg_q

        return resolved

    async def _resolve_sell_quotes_batch(
        self,
        item_ids: Sequence[str],
        *,
        location_ids: Sequence[str],
        now: datetime,
        max_age_hours: int,
        quality: int | None = None,
    ) -> dict[str, list[CityQuote]]:
        """Resolve sell quotes per item across ``location_ids`` from Postgres with AODP snapshot fallback."""
        unique_items = sorted({i.strip() for i in item_ids if i.strip()})
        if not unique_items:
            return {}

        quote_cutoff = now - timedelta(hours=max_age_hours)
        pg_book = await self._market_repo.get_top_of_book_batch(
            item_ids=unique_items,
            location_ids=location_ids,
            now=now,
            max_age_hours=max_age_hours,
            quality=quality,
        )
        snapshots = await self._math_repo.get_aodp_snapshots(
            item_ids=unique_items,
            location_ids=location_ids,
            now=now,
            max_age_hours=max_age_hours,
            quality=quality if quality is not None else 1,
        )

        by_item: dict[str, list[CityQuote]] = {}
        for item_id in unique_items:
            quotes: list[CityQuote] = []
            for loc_id in location_ids:
                pg_row = pg_book.get((item_id, loc_id))
                if pg_row is not None and pg_row.sell_price_min is not None and pg_row.sell_price_min > 0:
                    quotes.append(
                        CityQuote(
                            location_id=loc_id,
                            location_name=_city_name(loc_id),
                            buy_price_max=pg_row.buy_price_max,
                            sell_price_min=pg_row.sell_price_min,
                            observed_at=pg_row.sell_updated_at or pg_row.latest_updated_at,
                            source="market_orders",
                        )
                    )
                    continue
                snap = snapshots.get((item_id, loc_id))
                if (
                    snap is not None
                    and snap.sell_price_min is not None
                    and snap.sell_price_min > 0
                    and snap.sell_price_min_at is not None
                    and snap.sell_price_min_at >= quote_cutoff
                ):
                    fresh_buy = (
                        snap.buy_price_max
                        if (
                            snap.buy_price_max is not None
                            and snap.buy_price_max > 0
                            and snap.buy_price_max_at is not None
                            and snap.buy_price_max_at >= quote_cutoff
                        )
                        else None
                    )
                    quotes.append(
                        CityQuote(
                            location_id=loc_id,
                            location_name=_city_name(loc_id),
                            buy_price_max=fresh_buy,
                            sell_price_min=snap.sell_price_min,
                            observed_at=snap.sell_price_min_at,
                            source="aodp_snapshot",
                        )
                    )
            by_item[item_id] = quotes
        return by_item

    # --- AODP REST Fallback Refresh (with Cooldown) ---

    async def refresh_missing_from_aodp(
        self,
        payload: RefreshAodpRequest,
        *,
        now: datetime | None = None,
    ) -> RefreshAodpResponse:
        """Fetch fallback quotes from AODP REST API into ``aodp_price_snapshots`` with cooldown."""
        if self._aodp_client is None:
            raise ValidationError("AODP REST client is not configured.")

        ts = now or datetime.now(UTC)
        cooldown_sec = settings.AODP_FALLBACK_COOLDOWN_SECONDS
        unique_items = list(dict.fromkeys(item.strip() for item in payload.item_ids if item.strip()))
        if not unique_items:
            raise ValidationError("At least one valid item_id is required.")

        db_last_fetches: dict[str, datetime] = {}
        if not payload.force and cooldown_sec > 0:
            db_last_fetches = await self._math_repo.get_latest_snapshot_fetch_times(unique_items)

        # Synchronously claim eligible items right after DB read so concurrent callers never duplicate HTTP calls.
        to_fetch, skipped = self._cooldown_tracker.claim_inflight(
            unique_items,
            db_last_fetches=db_last_fetches,
            now=ts,
            cooldown_seconds=cooldown_sec,
            force=payload.force,
        )

        if not to_fetch:
            return RefreshAodpResponse(
                requested_count=len(unique_items),
                fetched_item_count=0,
                skipped_cooldown_count=skipped,
                snapshots_upserted=0,
                cooldown_seconds=cooldown_sec,
            )

        locations = SELL_CITY_IDS if payload.include_sell_cities else ROYAL_CITY_IDS
        partial_warning: str | None = None
        succeeded_items: list[str] = list(to_fetch)
        try:
            # Release any read-only DB transaction/connection before external HTTP I/O.
            await self._math_repo.release_read_transaction()
            try:
                entries = await self._aodp_client.fetch_prices(to_fetch, location_ids=locations, qualities=(1,))
            except AodpPartialFetchError as exc:
                entries = exc.entries
                succeeded_items = list(exc.succeeded_item_ids)
                partial_warning = (
                    f"Partial AODP refresh: saved {len(succeeded_items)}/{len(to_fetch)} items "
                    f"(chunk {exc.failed_chunk_index + 1}/{exc.total_chunks} failed: {exc.message})"
                )
            writes = [
                AodpSnapshotWrite(
                    item_id=e.item_id,
                    location_id=e.location_id,
                    quality=e.quality,
                    sell_price_min=e.sell_price_min,
                    sell_price_min_at=e.sell_price_min_at,
                    buy_price_max=e.buy_price_max,
                    buy_price_max_at=e.buy_price_max_at,
                )
                for e in entries
            ]
            upserted = await self._math_repo.upsert_aodp_snapshots(writes, fetched_at=ts)
            if succeeded_items:
                self._cooldown_tracker.mark(succeeded_items, ts)
        finally:
            self._cooldown_tracker.release_inflight(to_fetch)

        return RefreshAodpResponse(
            requested_count=len(unique_items),
            fetched_item_count=len(succeeded_items),
            skipped_cooldown_count=skipped,
            snapshots_upserted=upserted,
            cooldown_seconds=cooldown_sec,
            partial_failure=partial_warning is not None,
            warning=partial_warning,
        )

    # --- Primary #1: Black Market Capes ---

    async def calculate_capes_bm(
        self,
        *,
        tiers: Sequence[int] = (5, 6),
        factions: Sequence[str] | None = None,
        tax: MarketTaxConfig,
        use_my_buy_orders: bool = False,
        only_profitable: bool = False,
        min_profit: int = 0,
        cape_station_fee_per_100: int = 0,
        now: datetime | None = None,
    ) -> CapesBmResponse:
        """Calculate Black Market fast-sell profitability for all requested faction capes."""
        ts = now or datetime.now(UTC)
        clean_tiers = sorted({t for t in tiers if 4 <= t <= 8})
        if not clean_tiers:
            raise ValidationError("At least one valid cape tier in 4..8 is required.")
        if cape_station_fee_per_100 < 0:
            raise ValidationError("cape_station_fee_per_100 must be >= 0.")

        selected_factions: list[CapeFactionSpec]
        if factions:
            selected_factions = []
            for key in factions:
                spec = CAPE_FACTIONS_BY_KEY.get(key.strip().lower())
                if spec is None:
                    raise ValidationError(f"Unknown cape faction key: '{key}'.")
                if spec not in selected_factions:
                    selected_factions.append(spec)
        else:
            selected_factions = list(ALL_CAPE_FACTIONS)

        component_ids = required_cape_component_ids(clean_tiers, selected_factions)
        cape_item_ids = [
            faction_cape_item_id(fac, tier, ench)
            for tier in clean_tiers
            for fac in selected_factions
            for ench in range(4)
        ]

        quotes = await self.resolve_component_prices(
            sorted(component_ids),
            tax=tax,
            now=ts,
            use_my_buy_orders=use_my_buy_orders,
        )
        bm_books = await self._market_repo.get_bm_buy_orderbooks_batch(
            item_ids=cape_item_ids,
            now=ts,
            bm_location_id=BLACK_MARKET_ID,
            max_age_hours=settings.MATH_COMPONENT_STALE_HOURS,
        )
        bm_volumes = await self._market_repo.get_daily_volumes_batch(
            item_ids=cape_item_ids,
            location_ids=(BLACK_MARKET_ID,),
            now=ts,
            days=7,
        )
        catalog = await self._catalog_repo.get_items_by_unique_names(sorted(component_ids | set(cape_item_ids)))

        cape_item_values: dict[str, int] | None = None
        if cape_station_fee_per_100 > 0:
            cape_recipes = await self._math_repo.list_recipes(category="cape", tiers=clean_tiers)
            cape_item_values = {r.item_id: r.item_value for r in cape_recipes if r.item_value > 0}

        all_rows: list[CapeBmRowDTO] = []
        scanned_fresh = 0
        scanned_warn = 0
        profitable_q12 = 0
        profitable_q34 = 0

        for tier in clean_tiers:
            for fac in selected_factions:
                chain = evaluate_faction_cape_chain(
                    fac,
                    tier,
                    quotes,
                    station_fee_per_100=cape_station_fee_per_100,
                    item_values_by_id=cape_item_values,
                )
                for ench in range(4):
                    ev = chain[ench]
                    bm_orders, latest_my, latest_any = _filter_bm_orders_for_scan(bm_books.get(ev.item_id, []))
                    tuples = [(o.unit_price, o.amount, o.quality) for o in bm_orders]

                    q12_eval = evaluate_bm_fast_sell_bucket("q1_q2", tuples, ev.unit_cost, tax)
                    q34_eval = evaluate_bm_fast_sell_bucket("q3_q4", tuples, ev.unit_cost, tax)

                    freshness, age_min = classify_bm_freshness(
                        latest_my,
                        latest_any,
                        ts,
                        fresh_minutes=settings.MATH_BM_FRESH_MINUTES,
                        warn_minutes=settings.MATH_BM_WARN_MINUTES,
                    )

                    if freshness == "fresh":
                        scanned_fresh += 1
                    elif freshness == "warn":
                        scanned_warn += 1
                    if q12_eval.profitable_qty > 0:
                        profitable_q12 += 1
                    if q34_eval.profitable_qty > 0:
                        profitable_q34 += 1

                    max_bucket_profit = max(q12_eval.total_profit, q34_eval.total_profit)
                    if only_profitable and q12_eval.profitable_qty == 0 and q34_eval.profitable_qty == 0:
                        continue
                    if min_profit > 0 and max_bucket_profit < min_profit:
                        continue

                    cat_item = catalog.get(ev.item_id)
                    comp_dtos: list[IngredientBreakdownDTO] = []
                    for comp in ev.components:
                        c_quote = quotes.get(comp.item_id)
                        c_item = catalog.get(comp.item_id)
                        comp_dtos.append(
                            IngredientBreakdownDTO(
                                item_id=comp.item_id,
                                display_name_ru=c_item.name_ru if c_item is not None else None,
                                display_name_en=c_item.name_en if c_item is not None else None,
                                count=comp.count,
                                returnable=comp.returnable,
                                unit_price=c_quote.unit_price if c_quote is not None else None,
                                effective_buy_price=c_quote.effective_buy_price if c_quote is not None else None,
                                source=c_quote.source if c_quote is not None else "needs_input",
                                location_name=c_quote.location_name if c_quote is not None else None,
                            )
                        )

                    all_rows.append(
                        CapeBmRowDTO(
                            item_id=ev.item_id,
                            faction_key=fac.key,
                            faction_name_ru=fac.display_name_ru,
                            faction_name_en=fac.display_name_en,
                            display_name_ru=cat_item.name_ru if cat_item is not None else None,
                            display_name_en=cat_item.name_en if cat_item is not None else None,
                            tier=tier,
                            enchant=ench,
                            unit_cost=ev.unit_cost,
                            station_fee=ev.station_fee,
                            craft_method=ev.method,
                            path_a_cost=ev.path_a_cost,
                            path_b_cost=ev.path_b_cost,
                            components=comp_dtos,
                            missing_items=list(ev.missing_items),
                            q1_q2=_to_bucket_dto(q12_eval),
                            q3_q4=_to_bucket_dto(q34_eval),
                            bm_freshness=freshness,
                            bm_age_minutes=age_min,
                            bm_daily_volume=bm_volumes.get((ev.item_id, BLACK_MARKET_ID)),
                        )
                    )

        all_rows.sort(
            key=lambda r: (
                -(r.q1_q2.total_profit),
                -(r.q3_q4.total_profit),
                r.tier,
                r.faction_key,
                r.enchant,
            )
        )

        checklist = _build_scan_checklist(quotes, catalog)
        return CapesBmResponse(
            computed_at=ts,
            tiers=clean_tiers,
            total_variants=len(clean_tiers) * len(selected_factions) * 4,
            scanned_fresh_count=scanned_fresh,
            scanned_warn_count=scanned_warn,
            profitable_q1_q2_count=profitable_q12,
            profitable_q3_q4_count=profitable_q34,
            rows=all_rows,
            scan_checklist=checklist,
        )

    # --- Primary #2: Fish Sauces & Cooking ---

    async def calculate_cooking(
        self,
        *,
        rrr_pct: Decimal = Decimal("47.9"),
        tax: MarketTaxConfig,
        query: str | None = None,
        tiers: Sequence[int] | None = None,
        manual_fillet_price: int | None = None,
        fillet_delta: int = 0,
        use_my_buy_orders: bool = False,
        focus_cost_efficiency: int = 0,
        use_focus: bool = True,
        limit: int = 100,
        now: datetime | None = None,
    ) -> CookingResponse:
        """Evaluate fish fillet sources, fish sauces (0% RRR), and cooking recipes (RRR on food+sauces)."""
        if rrr_pct < Decimal("0") or rrr_pct >= Decimal("100"):
            raise ValidationError("rrr_pct must be in [0, 100).")
        if focus_cost_efficiency < 0 or focus_cost_efficiency > 50_000:
            raise ValidationError("focus_cost_efficiency must be in [0, 50000].")

        clean_tiers: list[int] | None = None
        if tiers is not None:
            raw_tiers = list(tiers)
            if not raw_tiers or any(t < 1 or t > 8 for t in raw_tiers):
                raise ValidationError("Food tiers must be integers in 1..8.")
            clean_tiers = sorted(set(raw_tiers))

        ts = now or datetime.now(UTC)
        recipes = await self._math_repo.list_recipes(category="food", tiers=clean_tiers)
        total_recipes = len(recipes)

        # Smart search filter using parse_item_search_query (supports 'омлет 7.2', 'рагу 8.1', 'T7_MEAL_...', RU/EN)
        if query and query.strip():
            parsed_q = parse_item_search_query(query)
            base_food_catalog = await self._catalog_repo.get_items_by_unique_names([r.item_id for r in recipes])
            lower_words = [w.casefold() for w in parsed_q.words if w.strip()]
            filtered_recipes: list[CraftRecipeSpec] = []
            for rec in recipes:
                if parsed_q.tier is not None and rec.tier != parsed_q.tier:
                    continue
                if parsed_q.enchant is not None and rec.enchant != parsed_q.enchant:
                    continue
                if lower_words:
                    cat = base_food_catalog.get(rec.item_id)
                    haystack = " ".join(
                        part
                        for part in (
                            rec.item_id,
                            cat.name_ru if cat and cat.name_ru else "",
                            cat.name_en if cat and cat.name_en else "",
                        )
                        if part
                    ).casefold()
                    if not all(tok in haystack for tok in lower_words):
                        continue
                filtered_recipes.append(rec)
            recipes = filtered_recipes
        recipe_ids = [r.item_id for r in recipes]

        # Collect all fish/sauce + recipe ingredient IDs in one batch
        sauce_and_fish_ids: set[str] = {
            CHOPPED_FISH_ITEM_ID,
            SEAWEED_ITEM_ID,
            *(f.item_id for f in FISH_FILLET_TABLE),
            *(s.item_id for s in SAUCE_SPECS),
        }
        ingredient_ids: set[str] = set(sauce_and_fish_ids)
        for rec in recipes:
            for ing in rec.ingredients:
                ingredient_ids.add(ing.item_id)

        quotes = await self.resolve_component_prices(
            sorted(ingredient_ids),
            tax=tax,
            now=ts,
            use_my_buy_orders=use_my_buy_orders,
        )

        # Fetch Chopped Fish direct sell price + dish sell prices across 7 sell cities
        sell_target_ids = sorted({CHOPPED_FISH_ITEM_ID, *(r.item_id for r in recipes)})
        sell_quotes_by_item = await self._resolve_sell_quotes_batch(
            sell_target_ids,
            location_ids=SELL_CITY_IDS,
            now=ts,
            max_age_hours=settings.MATH_COMPONENT_STALE_HOURS,
        )
        chopped_sell_quotes = [
            q
            for q in sell_quotes_by_item.get(CHOPPED_FISH_ITEM_ID, [])
            if q.sell_price_min is not None and q.sell_price_min > 0
        ]
        # Filter extreme low snipe/troll sell outliers for Chopped Fish before taking minimum.
        if len(chopped_sell_quotes) >= 3:
            sorted_cs = sorted(q.sell_price_min for q in chopped_sell_quotes if q.sell_price_min is not None)
            mid_cs = len(sorted_cs) // 2
            med_cs = sorted_cs[mid_cs] if len(sorted_cs) % 2 == 1 else (sorted_cs[mid_cs - 1] + sorted_cs[mid_cs]) // 2
            filtered_cs = [
                q
                for q in chopped_sell_quotes
                if q.sell_price_min is not None and Decimal(q.sell_price_min) >= Decimal("0.25") * Decimal(med_cs)
            ]
            if filtered_cs:
                chopped_sell_quotes = filtered_cs
        chopped_buy_q = quotes.get(CHOPPED_FISH_ITEM_ID)
        if chopped_buy_q is not None and not chopped_buy_q.is_missing and chopped_buy_q.unit_price:
            min_plausible_sell = Decimal("0.5") * Decimal(chopped_buy_q.unit_price)
            plausible_cs = [
                q
                for q in chopped_sell_quotes
                if q.sell_price_min is not None and Decimal(q.sell_price_min) >= min_plausible_sell
            ]
            chopped_sell_quotes = plausible_cs
        best_chopped_sell = (
            min(chopped_sell_quotes, key=lambda q: (q.sell_price_min or 0, q.location_id))
            if chopped_sell_quotes
            else None
        )

        fillet_analysis = evaluate_fillet_sources(
            quotes,
            chopped_fish_sell_price=best_chopped_sell.sell_price_min if best_chopped_sell is not None else None,
            chopped_fish_sell_location_name=(
                best_chopped_sell.location_name if best_chopped_sell is not None else None
            ),
            manual_fillet_price=manual_fillet_price,
            fillet_delta=fillet_delta,
        )
        sauce_evals = evaluate_sauces(fillet_analysis.chosen_fillet_price, quotes)
        sauce_eval_by_id = {s.item_id: s for s in sauce_evals}
        sauce_cost_overrides = {s.item_id: s.effective_cost for s in sauce_evals if s.effective_cost is not None}

        # Derive source label for crafted fish sauces from underlying fillet/seaweed inputs
        seaweed_q = quotes.get(SEAWEED_ITEM_ID)
        best_fillet_id = (
            fillet_analysis.best_market_option.item_id if fillet_analysis.best_market_option is not None else None
        )
        fillet_q = quotes.get(best_fillet_id) if best_fillet_id is not None else None
        if manual_fillet_price is not None and manual_fillet_price > 0:
            crafted_sauce_source: PriceSourceKind = "override"
        elif fillet_q is not None and not fillet_q.is_missing:
            crafted_sauce_source = fillet_q.source
        elif seaweed_q is not None and not seaweed_q.is_missing:
            crafted_sauce_source = seaweed_q.source
        else:
            crafted_sauce_source = "postgres"

        volumes = await self._market_repo.get_daily_volumes_batch(
            item_ids=[r.item_id for r in recipes],
            location_ids=SELL_CITY_IDS,
            now=ts,
            days=7,
        )
        all_catalog = await self._catalog_repo.get_items_by_unique_names(sorted(ingredient_ids | set(recipe_ids)))

        dish_rows: list[CookingDishRowDTO] = []
        for rec in recipes:
            ev = evaluate_cooking_recipe(
                rec,
                quotes,
                sell_quotes_by_item.get(rec.item_id, []),
                rrr_pct=rrr_pct,
                tax=tax,
                focus_cost_efficiency=focus_cost_efficiency,
                sauce_cost_overrides=sauce_cost_overrides,
            )
            cat = all_catalog.get(rec.item_id)
            base_id = rec.item_id.split("@", 1)[0]
            is_pinned = base_id in _PINNED_COOKING_BASES

            ing_dtos: list[IngredientBreakdownDTO] = []
            for ing in rec.ingredients:
                iq = quotes.get(ing.item_id)
                icat = all_catalog.get(ing.item_id)
                sauce_ev = sauce_eval_by_id.get(ing.item_id)
                if sauce_ev is not None and sauce_ev.recommended_method == "craft" and sauce_ev.effective_cost:
                    # Prefer raw market unit_price if present to avoid feeding post-fee craft cost into overrides.
                    ing_unit_price: int | None = (
                        iq.unit_price if (iq is not None and iq.unit_price is not None) else sauce_ev.effective_cost
                    )
                    ing_eff_price: int | None = sauce_ev.effective_cost
                    ing_source: PriceSourceKind = crafted_sauce_source
                    ing_loc_name: str | None = "Craft Sauce"
                else:
                    ing_unit_price = iq.unit_price if iq is not None else None
                    ing_eff_price = sauce_cost_overrides.get(ing.item_id)
                    if ing_eff_price is None and iq is not None:
                        ing_eff_price = iq.effective_buy_price
                    ing_source = iq.source if iq is not None else "needs_input"
                    ing_loc_name = iq.location_name if iq is not None else None
                ing_dtos.append(
                    IngredientBreakdownDTO(
                        item_id=ing.item_id,
                        display_name_ru=icat.name_ru if icat is not None else None,
                        display_name_en=icat.name_en if icat is not None else None,
                        count=ing.count,
                        returnable=ing.returnable,
                        unit_price=ing_unit_price,
                        effective_buy_price=ing_eff_price,
                        source=ing_source,
                        location_name=ing_loc_name,
                    )
                )

            vol = volumes.get((rec.item_id, ev.best_sell_location_id)) if ev.best_sell_location_id is not None else None
            dish_rows.append(
                CookingDishRowDTO(
                    item_id=rec.item_id,
                    display_name_ru=cat.name_ru if cat is not None else None,
                    display_name_en=cat.name_en if cat is not None else None,
                    tier=ev.tier,
                    enchant=ev.enchant,
                    amount_crafted=ev.amount_crafted,
                    crafting_focus=ev.crafting_focus,
                    base_crafting_focus=ev.base_crafting_focus,
                    effective_focus_cost=ev.crafting_focus,
                    rrr_pct=ev.rrr_pct,
                    ingredients_cost=ev.ingredients_cost,
                    station_fee=ev.station_fee,
                    total_batch_cost=ev.total_batch_cost,
                    unit_cost=ev.unit_cost,
                    best_sell_location_id=ev.best_sell_location_id,
                    best_sell_location_name=ev.best_sell_location_name,
                    best_sell_price=ev.best_sell_price,
                    net_unit_revenue=ev.net_unit_revenue,
                    profit_per_unit=ev.profit_per_unit,
                    profit_per_batch=ev.profit_per_batch,
                    roi_pct=ev.roi_pct,
                    silver_per_focus=ev.silver_per_focus if use_focus else None,
                    daily_volume=vol,
                    is_pinned=is_pinned,
                    ingredients=ing_dtos,
                    missing_items=list(ev.missing_items),
                )
            )

        dish_rows.sort(
            key=lambda d: (
                not d.is_pinned,
                d.profit_per_batch is None,
                -(d.profit_per_batch if d.profit_per_batch is not None else 0),
                d.tier,
                d.item_id,
            )
        )
        dish_rows = dish_rows[:limit]

        fillet_dto = FilletAnalysisDTO(
            options=[
                FilletSourceOptionDTO(
                    item_id=opt.item_id,
                    display_name_ru=all_catalog[opt.item_id].name_ru if opt.item_id in all_catalog else None,
                    display_name_en=all_catalog[opt.item_id].name_en if opt.item_id in all_catalog else None,
                    kind=opt.kind,
                    tier=opt.tier,
                    fillets_per_unit=opt.fillets_per_unit,
                    raw_unit_price=opt.raw_unit_price,
                    cost_per_fillet=opt.cost_per_fillet,
                    location_name=opt.location_name,
                )
                for opt in fillet_analysis.options
            ],
            best_market_item_id=(
                fillet_analysis.best_market_option.item_id if fillet_analysis.best_market_option is not None else None
            ),
            best_market_cost_per_fillet=(
                fillet_analysis.best_market_option.cost_per_fillet
                if fillet_analysis.best_market_option is not None
                else None
            ),
            chosen_fillet_price=fillet_analysis.chosen_fillet_price,
            manual_fillet_price=fillet_analysis.manual_fillet_price,
            fillet_delta=fillet_analysis.fillet_delta,
        )

        sauce_dtos = [
            SauceEvaluationDTO(
                level=s.level,
                item_id=s.item_id,
                display_name_ru=all_catalog[s.item_id].name_ru if s.item_id in all_catalog else None,
                display_name_en=all_catalog[s.item_id].name_en if s.item_id in all_catalog else None,
                fillets_required=s.fillets_required,
                seaweed_required=s.seaweed_required,
                craft_cost=s.craft_cost,
                buy_cost=s.buy_cost,
                effective_cost=s.effective_cost,
                recommended_method=s.recommended_method,
                savings_vs_buy=s.savings_vs_buy,
            )
            for s in sauce_evals
        ]

        # Build actionable inline scan_checklist (ingredients + sauces + chopped fish + seaweed)
        # AND full missing_aodp_item_ids (also includes 16 T1-T8 fish + dishes missing sell quotes).
        relevant_missing_ids: set[str] = {
            CHOPPED_FISH_ITEM_ID,
            SEAWEED_ITEM_ID,
            *(s.item_id for s in SAUCE_SPECS),
        }
        for dish in dish_rows:
            relevant_missing_ids.update(dish.missing_items)
        checklist = _build_scan_checklist(quotes, all_catalog, only_items=sorted(relevant_missing_ids))

        aodp_missing: list[str] = []
        aodp_seen: set[str] = set()

        def _add_aodp(item_id: str) -> None:
            if item_id and item_id not in aodp_seen:
                aodp_seen.add(item_id)
                aodp_missing.append(item_id)

        # Priority 1: Chopped Fish, Seaweed, Fish Sauces, and 16 T1-T8 Fish
        for core_id in (
            CHOPPED_FISH_ITEM_ID,
            SEAWEED_ITEM_ID,
            *(s.item_id for s in SAUCE_SPECS),
            *(f.item_id for f in FISH_FILLET_TABLE),
        ):
            q = quotes.get(core_id)
            if q is None or q.is_missing:
                _add_aodp(core_id)
        # Priority 2: Missing dish ingredients
        for item in checklist:
            _add_aodp(item.item_id)
        # Priority 3: Dishes missing sell quotes (pinned dishes are already sorted first)
        for dish in dish_rows:
            if dish.best_sell_price is None:
                _add_aodp(dish.item_id)

        seaweed_dto = _to_quote_dto(seaweed_q, all_catalog) if seaweed_q is not None else None

        return CookingResponse(
            computed_at=ts,
            rrr_pct=rrr_pct,
            total_recipes=total_recipes,
            seaweed_quote=seaweed_dto,
            fillet_analysis=fillet_dto,
            sauces=sauce_dtos,
            dishes=dish_rows,
            scan_checklist=checklist,
            missing_aodp_item_ids=aodp_missing,
        )

    # --- Secondary: Enchanting Calculator ---

    async def calculate_enchant(
        self,
        *,
        tier: int | None = None,
        artifact_count: int | None = None,
        item_id: str | None = None,
        base_price: int | None = None,
        tax: MarketTaxConfig,
        sell_tax_mode: str = "sell_order",
        use_my_buy_orders: bool = False,
        now: datetime | None = None,
    ) -> EnchantResponse:
        """Calculate enchanting costs for ``96 / 192 / 288 / 384`` slots across ``.0 -> .3``."""
        clean_item_base = item_id.strip().split("@", 1)[0].upper() if item_id and item_id.strip() else None
        resolved_tier = tier
        if clean_item_base is not None:
            item_tier, _, _ = parse_item_metadata(clean_item_base)
            if item_tier is not None:
                if item_tier < 4 or item_tier > 8:
                    raise ValidationError(
                        f"Item '{clean_item_base}' tier T{item_tier} is not enchantable (must be T4..T8)."
                    )
                if resolved_tier is None:
                    resolved_tier = item_tier
                elif resolved_tier != item_tier:
                    raise ValidationError(
                        f"Tier {resolved_tier} does not match item_id '{clean_item_base}' (T{item_tier})."
                    )
        if resolved_tier is None:
            resolved_tier = 6
        if resolved_tier < 4 or resolved_tier > 8:
            raise ValidationError("Enchanting supports tiers 4..8.")

        resolved_slot = artifact_count
        if resolved_slot is None and clean_item_base is not None:
            resolved_slot = detect_enchant_slot(clean_item_base)
        if resolved_slot is None:
            resolved_slot = 96
        if resolved_slot not in ENCHANT_SLOT_COUNTS:
            raise ValidationError(f"artifact_count must be one of {ENCHANT_SLOT_COUNTS}.")

        ts = now or datetime.now(UTC)
        rune_id = enchant_material_item_id(resolved_tier, 1)
        soul_id = enchant_material_item_id(resolved_tier, 2)
        relic_id = enchant_material_item_id(resolved_tier, 3)

        mat_ids = [rune_id, soul_id, relic_id]
        resolve_ids = list(mat_ids)
        if use_my_buy_orders and clean_item_base is not None and (base_price is None or base_price <= 0):
            resolve_ids.append(clean_item_base)
        mat_quotes = await self.resolve_component_prices(
            resolve_ids,
            tax=tax,
            now=ts,
            use_my_buy_orders=use_my_buy_orders,
        )

        item_prices_by_enchant: dict[int, int | None] = {0: base_price, 1: None, 2: None, 3: None}
        target_prices_by_enchant: dict[int, int | None] | None = None
        catalog_ids = list(mat_ids)

        if clean_item_base is not None:
            variant_ids = [clean_item_base, f"{clean_item_base}@1", f"{clean_item_base}@2", f"{clean_item_base}@3"]
            catalog_ids.extend(variant_ids)
            # Enforce quality=1 so Q1 start items are never compared against Q4/Q5 listings.
            sell_quotes = await self._resolve_sell_quotes_batch(
                variant_ids,
                location_ids=ROYAL_CITY_IDS,
                now=ts,
                max_age_hours=settings.MATH_COMPONENT_STALE_HOURS,
                quality=1,
            )
            for idx, vid in enumerate(variant_ids):
                if idx == 0 and base_price is not None and base_price > 0:
                    continue
                if idx == 0 and use_my_buy_orders:
                    base_buy_q = mat_quotes.get(clean_item_base)
                    if (
                        base_buy_q is not None
                        and not base_buy_q.is_missing
                        and base_buy_q.source == "my_buy_order"
                        and base_buy_q.effective_buy_price is not None
                        and base_buy_q.effective_buy_price > 0
                    ):
                        item_prices_by_enchant[0] = base_buy_q.effective_buy_price
                        continue
                prices = [
                    q.sell_price_min for q in sell_quotes.get(vid, []) if q.sell_price_min and q.sell_price_min > 0
                ]
                if prices:
                    item_prices_by_enchant[idx] = min(prices)

            # In bm_fast_sell mode, evaluate target sell revenue against live BM (3003) Q1 buy orders.
            if sell_tax_mode == "bm_fast_sell":
                bm_books = await self._market_repo.get_bm_buy_orderbooks_batch(
                    item_ids=variant_ids[1:],
                    now=ts,
                    bm_location_id=BLACK_MARKET_ID,
                    max_age_hours=settings.MATH_COMPONENT_STALE_HOURS,
                )
                target_prices_by_enchant = {0: item_prices_by_enchant[0], 1: None, 2: None, 3: None}
                for idx in (1, 2, 3):
                    coherent_bm, _, _ = _filter_bm_orders_for_scan(bm_books.get(variant_ids[idx], []))
                    q1_buys = [o.unit_price for o in coherent_bm if o.quality == 1 and o.unit_price > 0]
                    if q1_buys:
                        target_prices_by_enchant[idx] = max(q1_buys)

        catalog = await self._catalog_repo.get_items_by_unique_names(catalog_ids)
        relevant_buy_ids = set(mat_ids)
        if clean_item_base is not None:
            relevant_buy_ids.add(clean_item_base)
        active_tracked = await self._tracking_repo.list_active_for_cache()
        my_buy_dtos = [
            EnchantMyBuyOrderDTO(
                item_id=tr.item_id,
                display_name_ru=catalog[tr.item_id].name_ru if tr.item_id in catalog else None,
                display_name_en=catalog[tr.item_id].name_en if tr.item_id in catalog else None,
                location_id=tr.location_id,
                location_name=_city_name(tr.location_id),
                my_price=int(tr.my_price),
                my_amount=tr.my_amount,
                character_name=tr.character_name,
            )
            for tr in active_tracked
            if tr.auction_type == "request" and tr.quality == 1 and tr.item_id in relevant_buy_ids
        ]
        my_buy_dtos.sort(key=lambda o: (o.item_id, -o.my_price, o.location_id))

        ev = evaluate_enchanting(
            tier=resolved_tier,
            artifact_count=resolved_slot,
            item_prices_by_enchant=item_prices_by_enchant,
            material_prices=mat_quotes,
            tax=tax,
            sell_tax_mode=sell_tax_mode,
            target_prices_by_enchant=target_prices_by_enchant,
        )

        base_cat = catalog.get(clean_item_base) if clean_item_base is not None else None
        return EnchantResponse(
            computed_at=ts,
            item_id=clean_item_base,
            display_name_ru=base_cat.name_ru if base_cat is not None else None,
            display_name_en=base_cat.name_en if base_cat is not None else None,
            tier=resolved_tier,
            artifact_count=resolved_slot,
            rune_quote=_to_quote_dto(mat_quotes[rune_id], catalog),
            soul_quote=_to_quote_dto(mat_quotes[soul_id], catalog),
            relic_quote=_to_quote_dto(mat_quotes[relic_id], catalog),
            steps=[
                EnchantStepDTO(
                    from_enchant=s.from_enchant,
                    to_enchant=s.to_enchant,
                    materials_cost=s.materials_cost,
                    start_item_price=s.start_item_price,
                    total_cost=s.total_cost,
                    target_market_price=s.target_market_price,
                    net_sell_revenue=s.net_sell_revenue,
                    profit_vs_market=s.profit_vs_market,
                    roi_pct=s.roi_pct,
                    savings_vs_buying_target=s.savings_vs_buying_target,
                    missing_items=list(s.missing_items),
                )
                for s in ev.steps
            ],
            my_buy_orders=my_buy_dtos,
        )

    # --- Live Team Craft Run ('Ходка') with BM Drift Detection ---

    async def get_craft_run(
        self,
        *,
        tax: MarketTaxConfig,
        use_my_buy_orders: bool = False,
        cape_station_fee_per_100: int = 0,
        now: datetime | None = None,
    ) -> CraftRunResponse:
        """Return live team craft run with live cost/profit totals, BM drift warnings, and shopping list."""
        ts = now or datetime.now(UTC)
        rows = await self._math_repo.list_run_items()
        if not rows:
            return CraftRunResponse(
                computed_at=ts,
                items=[],
                shopping_list=[],
                total_quantity=0,
                uncrafted_quantity=0,
                total_expected_cost=0,
                total_expected_revenue=0,
                total_expected_profit=0,
                remaining_shopping_cost=0,
                live_total_cost=0,
                live_total_profit=0,
                drifted_count=0,
            )

        run_item_ids = sorted({r.item_id for r in rows})
        component_ids = sorted({comp_id for r in rows for comp_id in r.components_json})

        bm_books = await self._market_repo.get_bm_buy_orderbooks_batch(
            item_ids=run_item_ids,
            now=ts,
            bm_location_id=BLACK_MARKET_ID,
            max_age_hours=settings.MATH_COMPONENT_STALE_HOURS,
        )
        comp_quotes = await self.resolve_component_prices(
            component_ids,
            tax=tax,
            now=ts,
            use_my_buy_orders=use_my_buy_orders,
        )
        catalog = await self._catalog_repo.get_items_by_unique_names(component_ids)

        cape_item_values: dict[str, int] = {}
        if cape_station_fee_per_100 > 0:
            run_tiers = sorted({int(r.tier) for r in rows if 4 <= int(r.tier) <= 8})
            if run_tiers:
                cape_recipes = await self._math_repo.list_recipes(category="cape", tiers=run_tiers)
                cape_item_values = {r.item_id: r.item_value for r in cape_recipes if r.item_value > 0}

        # Sum total uncrafted planned quantity per (item_id, quality_bucket) across teammates' rows
        # so duplicate entries compete for the same live BM profitable depth.
        uncrafted_qty_by_key: dict[tuple[str, BmQualityBucket], int] = {}
        for row in rows:
            if not row.is_crafted:
                row_bucket: BmQualityBucket = "q3_q4" if row.quality_bucket == "q3_q4" else "q1_q2"
                key = (row.item_id, row_bucket)
                uncrafted_qty_by_key[key] = uncrafted_qty_by_key.get(key, 0) + int(row.quantity)

        item_responses: list[CraftRunItemResponse] = []
        shopping_inputs: list[tuple[int, Mapping[str, int]]] = []
        total_qty = 0
        uncrafted_qty = 0
        total_cost = 0
        total_rev = 0
        total_profit = 0
        live_total_cost = 0
        live_total_profit = 0
        drifted_count = 0

        # Shared mutable BM buy-order ladders per (item_id, bucket) so duplicate uncrafted rows
        # never double-count top BM buy levels and excess units never fabricate positive profit.
        shared_ladders: dict[tuple[str, BmQualityBucket], list[list[int]]] = {}
        ladder_has_orders: dict[tuple[str, BmQualityBucket], bool] = {}

        def _get_shared_ladder(
            item_id: str,
            bucket_name: BmQualityBucket,
            order_tuples: Sequence[tuple[int, int, int]],
        ) -> tuple[list[list[int]], bool]:
            lkey = (item_id, bucket_name)
            if lkey not in shared_ladders:
                allowed_q = (1, 2) if bucket_name == "q1_q2" else (3, 4)
                filtered = sorted(
                    ((price, amt) for price, amt, q in order_tuples if q in allowed_q and price > 0 and amt > 0),
                    key=lambda pair: -pair[0],
                )
                shared_ladders[lkey] = [[price, amt] for price, amt in filtered]
                ladder_has_orders[lkey] = bool(filtered)
            return shared_ladders[lkey], ladder_has_orders[lkey]

        for row in rows:
            total_qty += row.quantity
            total_cost += row.expected_unit_cost * row.quantity
            total_rev += row.expected_unit_sell * row.quantity
            total_profit += row.expected_total_profit

            if not row.is_crafted:
                uncrafted_qty += row.quantity
                if not row.is_bought:
                    shopping_inputs.append((row.quantity, row.components_json))

            bm_orders, _, _ = _filter_bm_orders_for_scan(bm_books.get(row.item_id, []))
            tuples = [(o.unit_price, o.amount, o.quality) for o in bm_orders]
            bucket: BmQualityBucket = "q3_q4" if row.quality_bucket == "q3_q4" else "q1_q2"

            # Prefer live component cost (+ optional cape station fee) when all components have fresh quotes.
            live_comp_cost = self._compute_live_run_unit_cost(row.components_json, comp_quotes)
            row_station_fee = 0
            if cape_station_fee_per_100 > 0:
                iv = self._resolve_run_cape_item_value(
                    item_id=row.item_id,
                    tier=int(row.tier),
                    craft_method=row.craft_method,
                    components_json=row.components_json,
                    cape_item_values=cape_item_values,
                )
                if iv > 0:
                    row_station_fee = station_usage_fee(iv, 1, cape_station_fee_per_100)
            live_unit_cost = (live_comp_cost + row_station_fee) if live_comp_cost is not None else None
            effective_unit_cost = live_unit_cost if live_unit_cost is not None else int(row.expected_unit_cost)

            bucket_eval = evaluate_bm_fast_sell_bucket(bucket, tuples, effective_unit_cost, tax)
            ladder, has_any_bm = _get_shared_ladder(row.item_id, bucket, tuples)
            if has_any_bm:
                # Crafted rows evaluate on a read-only snapshot so they do not consume BM depth from uncrafted rows.
                ladder_for_row = [[p, a] for p, a in ladder] if row.is_crafted else ladder
                live_row_profit = self._consume_live_run_profit(
                    quantity=int(row.quantity),
                    unit_cost=effective_unit_cost,
                    ladder=ladder_for_row,
                    tax=tax,
                )
            else:
                live_row_profit = None
            effective_row_profit = live_row_profit if live_row_profit is not None else int(row.expected_total_profit)
            live_total_cost += effective_unit_cost * int(row.quantity)
            live_total_profit += effective_row_profit

            planned_for_drift = (
                uncrafted_qty_by_key.get((row.item_id, bucket), int(row.quantity))
                if not row.is_crafted
                else int(row.quantity)
            )
            drift_eval = evaluate_run_item_drift(planned_for_drift, bucket_eval)
            if not row.is_crafted and drift_eval.is_drifted:
                drifted_count += 1

            item_responses.append(
                CraftRunItemResponse(
                    id=row.id,
                    item_id=row.item_id,
                    display_name=row.display_name,
                    tier=int(row.tier),
                    enchant=int(row.enchant),
                    faction=row.faction,
                    quantity=int(row.quantity),
                    quality_bucket=bucket,
                    craft_method=row.craft_method,
                    components=dict(row.components_json),
                    expected_unit_cost=int(row.expected_unit_cost),
                    expected_unit_sell=int(row.expected_unit_sell),
                    expected_total_profit=int(row.expected_total_profit),
                    live_unit_cost=live_unit_cost,
                    live_total_profit=live_row_profit,
                    combined_planned_qty=planned_for_drift,
                    is_bought=bool(row.is_bought),
                    is_crafted=bool(row.is_crafted),
                    created_by=row.created_by,
                    created_at=row.created_at,
                    updated_at=row.updated_at,
                    drift=RunDriftDTO(
                        planned_qty=drift_eval.planned_qty,
                        current_profitable_qty=drift_eval.current_profitable_qty,
                        current_best_buy=drift_eval.current_best_buy,
                        is_drifted=drift_eval.is_drifted,
                        shortfall_qty=drift_eval.shortfall_qty,
                        reason=drift_eval.reason,
                    ),
                )
            )

        shopping_entries = aggregate_craft_run_shopping(shopping_inputs, comp_quotes)
        remaining_shopping_cost = sum(e.total_cost for e in shopping_entries if e.total_cost is not None)
        shopping_dtos = [
            ShoppingEntryDTO(
                item_id=e.item_id,
                display_name_ru=catalog[e.item_id].name_ru if e.item_id in catalog else None,
                display_name_en=catalog[e.item_id].name_en if e.item_id in catalog else None,
                quantity=e.quantity,
                unit_price=e.unit_price,
                effective_unit_price=e.effective_unit_price,
                total_cost=e.total_cost,
                source=e.source,
                location_id=e.location_id,
                location_name=e.location_name,
            )
            for e in shopping_entries
        ]

        return CraftRunResponse(
            computed_at=ts,
            items=item_responses,
            shopping_list=shopping_dtos,
            total_quantity=total_qty,
            uncrafted_quantity=uncrafted_qty,
            total_expected_cost=total_cost,
            total_expected_revenue=total_rev,
            total_expected_profit=total_profit,
            remaining_shopping_cost=remaining_shopping_cost,
            live_total_cost=live_total_cost,
            live_total_profit=live_total_profit,
            drifted_count=drifted_count,
        )

    async def add_craft_run_item(
        self,
        payload: CraftRunItemCreate,
        *,
        created_by: str | None = None,
    ) -> CraftRunItemResponse:
        """Persist a new planned item in the shared team craft run."""
        row = await self._math_repo.create_run_item(
            item_id=payload.item_id,
            display_name=payload.display_name,
            tier=payload.tier,
            enchant=payload.enchant,
            faction=payload.faction,
            quantity=payload.quantity,
            quality_bucket=payload.quality_bucket,
            craft_method=payload.craft_method,
            components_json=payload.components,
            expected_unit_cost=payload.expected_unit_cost,
            expected_unit_sell=payload.expected_unit_sell,
            expected_total_profit=payload.expected_total_profit,
            created_by=created_by,
        )
        return self._serialize_run_row(row)

    async def update_craft_run_item(
        self,
        run_item_id: uuid.UUID,
        payload: CraftRunItemUpdate,
    ) -> CraftRunItemResponse:
        """Update quantity or crafted toggle on a team craft-run item."""
        row = await self._math_repo.get_run_item(run_item_id)
        if row is None:
            raise NotFoundError(f"Craft run item {run_item_id} not found.")
        updated = await self._math_repo.update_run_item(
            row,
            quantity=payload.quantity,
            is_bought=payload.is_bought,
            is_crafted=payload.is_crafted,
        )
        return self._serialize_run_row(updated)

    async def delete_craft_run_item(self, run_item_id: uuid.UUID) -> None:
        """Delete one item from the team craft run."""
        deleted = await self._math_repo.delete_run_item(run_item_id)
        if not deleted:
            raise NotFoundError(f"Craft run item {run_item_id} not found.")

    async def clear_craft_run(self) -> int:
        """Clear all items from the current team craft run."""
        return await self._math_repo.clear_run_items()

    @staticmethod
    def _compute_live_run_unit_cost(
        components_json: Mapping[str, int],
        comp_quotes: Mapping[str, ComponentPriceQuote],
    ) -> int | None:
        """Compute live unit cost from current component quotes; returns ``None`` if incomplete."""
        if not components_json:
            return None
        total = 0
        has_any = False
        for comp_id, qty in components_json.items():
            if qty <= 0:
                continue
            has_any = True
            quote = comp_quotes.get(comp_id)
            if quote is None or quote.is_missing or quote.effective_buy_price is None or quote.effective_buy_price <= 0:
                return None
            total += quote.effective_buy_price * int(qty)
        return total if has_any else None

    @staticmethod
    def _resolve_run_cape_item_value(
        *,
        item_id: str,
        tier: int,
        craft_method: str,
        components_json: Mapping[str, int],
        cape_item_values: Mapping[str, int],
    ) -> int:
        """Resolve Toolmaker ``item_value`` matching ``evaluate_faction_cape_chain`` for Path A and Path B."""
        if craft_method != "enchant_faction":
            return cape_item_values.get(item_id, 0)
        # Path B (enchant_faction) pays Toolmaker fee once on the underlying crafted faction cape
        # whose enchant matches the T{tier}_CAPE[@e] base component.
        base_prefix = f"T{tier}_CAPE"
        base_enchant = 0
        for comp_id in components_json:
            if comp_id == base_prefix:
                base_enchant = 0
                break
            if comp_id.startswith(f"{base_prefix}@"):
                suffix = comp_id.rsplit("@", 1)[-1]
                if suffix.isascii() and suffix.isdigit():
                    base_enchant = int(suffix)
                    break
        faction_base = item_id.split("@", 1)[0]
        crafted_id = f"{faction_base}@{base_enchant}" if base_enchant > 0 else faction_base
        return cape_item_values.get(crafted_id, 0)

    @staticmethod
    def _consume_live_run_profit(
        *,
        quantity: int,
        unit_cost: int,
        ladder: list[list[int]],
        tax: MarketTaxConfig,
    ) -> int | None:
        """Consume ``quantity`` units from a mutable BM orderbook ladder (all orders, sorted DESC).

        Excess units beyond available BM orders are valued at ``min(0, last_net - unit_cost)``
        so nonexistent buy orders can NEVER fabricate positive profit.
        """
        if quantity <= 0:
            return None
        tax_pct = tax.effective_bm_fast_sell_tax_pct
        remaining = quantity
        profit = 0
        last_price: int | None = None
        for lvl in ladder:
            price, avail = lvl[0], lvl[1]
            last_price = price
            if avail <= 0:
                continue
            take = min(remaining, avail)
            net_unit = net_sell_revenue(price, tax_pct)
            profit += (net_unit - unit_cost) * take
            lvl[1] = avail - take
            remaining -= take
            if remaining == 0:
                break
        if remaining > 0 and last_price is not None:
            last_net = net_sell_revenue(last_price, tax_pct)
            profit += min(0, last_net - unit_cost) * remaining
        return profit

    @staticmethod
    def _serialize_run_row(row: CraftRunItem) -> CraftRunItemResponse:
        bucket: BmQualityBucket = "q3_q4" if row.quality_bucket == "q3_q4" else "q1_q2"
        return CraftRunItemResponse(
            id=row.id,
            item_id=row.item_id,
            display_name=row.display_name,
            tier=int(row.tier),
            enchant=int(row.enchant),
            faction=row.faction,
            quantity=int(row.quantity),
            quality_bucket=bucket,
            craft_method=row.craft_method,
            components=dict(row.components_json),
            expected_unit_cost=int(row.expected_unit_cost),
            expected_unit_sell=int(row.expected_unit_sell),
            expected_total_profit=int(row.expected_total_profit),
            is_bought=bool(row.is_bought),
            is_crafted=bool(row.is_crafted),
            created_by=row.created_by,
            created_at=row.created_at,
            updated_at=row.updated_at,
            drift=None,
        )

    # --- Manual Price Overrides & Catalog Search ---

    async def list_overrides(self) -> list[PriceOverrideResponse]:
        """List all manual team price overrides enriched with localized item and city names."""
        rows = await self._math_repo.list_overrides()
        if not rows:
            return []
        catalog = await self._catalog_repo.get_items_by_unique_names([r.item_id for r in rows])
        unknown_loc_ids = [
            r.location_id for r in rows if r.location_id and r.location_id not in AODP_LOCATION_ID_TO_NAME
        ]
        extra_locs = await self._catalog_repo.get_locations_by_ids(unknown_loc_ids) if unknown_loc_ids else {}
        responses: list[PriceOverrideResponse] = []
        for row in rows:
            item = catalog.get(row.item_id)
            loc_name: str | None = None
            if row.location_id:
                loc_name = AODP_LOCATION_ID_TO_NAME.get(row.location_id)
                if loc_name is None and row.location_id in extra_locs:
                    loc_name = extra_locs[row.location_id].name
                if loc_name is None:
                    loc_name = row.location_id
            responses.append(
                PriceOverrideResponse(
                    item_id=row.item_id,
                    display_name_ru=item.name_ru if item is not None else None,
                    display_name_en=item.name_en if item is not None else None,
                    location_id=row.location_id,
                    location_name=loc_name,
                    unit_price=int(row.unit_price),
                    note=row.note,
                    updated_by=row.updated_by,
                    updated_at=row.updated_at,
                )
            )
        return responses

    async def upsert_override(
        self,
        payload: PriceOverrideUpsert,
        *,
        updated_by: str | None = None,
    ) -> PriceOverrideResponse:
        """Insert or update a manual team price override."""
        loc = (normalize_location_id(payload.location_id) or "") if payload.location_id.strip() else ""
        row = await self._math_repo.upsert_override(
            item_id=payload.item_id,
            location_id=loc,
            unit_price=payload.unit_price,
            note=payload.note,
            updated_by=updated_by,
        )
        item = await self._catalog_repo.get_item_by_unique_name(row.item_id)
        loc_name: str | None = None
        if row.location_id:
            loc_name = AODP_LOCATION_ID_TO_NAME.get(row.location_id)
            if loc_name is None:
                loc_row = await self._catalog_repo.get_location_by_id(row.location_id)
                loc_name = loc_row.name if loc_row is not None else row.location_id
        return PriceOverrideResponse(
            item_id=row.item_id,
            display_name_ru=item.name_ru if item is not None else None,
            display_name_en=item.name_en if item is not None else None,
            location_id=row.location_id,
            location_name=loc_name,
            unit_price=int(row.unit_price),
            note=row.note,
            updated_by=row.updated_by,
            updated_at=row.updated_at,
        )

    async def delete_override(self, *, item_id: str, location_id: str = "") -> None:
        """Delete a manual team price override."""
        loc = (normalize_location_id(location_id) or "") if location_id.strip() else ""
        deleted = await self._math_repo.delete_override(item_id=item_id, location_id=loc)
        if not deleted:
            raise NotFoundError(f"Price override for item='{item_id}' location='{loc}' not found.")

    async def search_items(
        self,
        query: str,
        *,
        limit: int = 15,
        base_only: bool = False,
        min_tier: int | None = None,
    ) -> list[MathItemSearchHit]:
        """Search items catalog by RU/EN/ID/tier.enchant and attach auto-detected enchant slot."""
        rows = await self._catalog_repo.search_items(query, limit=limit, base_only=base_only, min_tier=min_tier)
        return [
            MathItemSearchHit(
                unique_name=row.unique_name,
                name_ru=row.name_ru,
                name_en=row.name_en,
                tier=row.tier,
                enchant=row.enchant,
                enchant_slot=detect_enchant_slot(row.unique_name),
            )
            for row in rows
        ]
