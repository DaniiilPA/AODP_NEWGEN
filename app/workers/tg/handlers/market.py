"""Handlers for ``/start``, ``/help``, ``/status``, ``/book``, ``/pause``, and ``/resume``."""

from __future__ import annotations

import re
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from aiogram import Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.catalog_parser import parse_item_metadata, parse_item_search_query
from app.core.math_engine.enchanting import ENCHANT_SLOT_COUNTS, detect_enchant_slot
from app.core.math_engine.types import MarketTaxConfig
from app.core.tg_formatting import (
    EXTRA_CITIES,
    ROYAL_CITIES,
    FormattedBookRow,
    FormattedEnchantStep,
    FormattedFoodRow,
    FormattedHeartbeat,
    FormattedSauceRow,
    format_enchant_card,
    format_food_card,
    format_item_button_label,
    format_orderbook_card,
    format_status_card,
    parse_silver_input,
    resolve_item_label,
)
from app.infra.nats_bus import EventBus
from app.repositories.catalog_repo import CatalogRepository
from app.repositories.market_repo import MarketRepository
from app.repositories.math_repo import MathRepository
from app.repositories.tracking_repo import TrackingRepository
from app.services.math_service import MathService
from app.workers.tg.callbacks import BookCB, EnchCB
from app.workers.tg.fsm import clear_input_state
from app.workers.tg.keyboards import build_book_items_keyboard, build_ench_items_keyboard

HELP_TEXT = (
    "<b>Albion Market Bot</b>\n\n"
    "Команды:\n"
    "• /orders — управление ордерами (перебитые + города)\n"
    "• /ignored — чёрный список предметов\n"
    "• /status — состояние NATS, БД и клиентов <code>-i</code>\n"
    "• /book &lt;предмет&gt; — быстрый стакан по городам\n"
    "• /watch &lt;предмет&gt; — вручную добавить ордер\n"
    "• /food [блюдо] — рыбные соусы + профит еды (Авал. омлет и др.)\n"
    "• /ench &lt;слот|предмет&gt; [тир] [цена] — расчёт зачарования (96/192/288/384)\n"
    "• /pause — тихий режим (только для твоего чата)\n"
    "• /resume — включить уведомления обратно"
)

ALL_BOOK_CITIES: tuple[tuple[str, str], ...] = (*ROYAL_CITIES, *EXTRA_CITIES)
_MAX_BOOK_PICKERS = 10
_RAW_ITEM_ID_RE = re.compile(r"^[A-Za-z0-9_@]+$")


def _oldest_order_ts(timestamps: Sequence[datetime]) -> datetime | None:
    return min(timestamps) if timestamps else None


def _has_tier_hint(tokens: Sequence[str]) -> bool:
    parsed = parse_item_search_query(" ".join(tokens))
    if parsed.tier is not None:
        return True
    return any(parse_item_metadata(tok)[0] is not None for tok in tokens if "_" in tok)


def _extract_ench_item_query_and_price(tokens: Sequence[str]) -> tuple[str, int | None]:
    """Split ``/ench <item query> [base price]`` supporting space-grouped silver like ``135 000``."""
    query_tokens = list(tokens)
    if len(query_tokens) < 2:
        return " ".join(query_tokens), None

    # Check space-separated thousand groups at the tail (e.g. ['135', '000'] or ['1', '250', '000']).
    idx = len(query_tokens) - 1
    tail_groups: list[str] = []
    while idx >= 1 and query_tokens[idx].isascii() and query_tokens[idx].isdigit() and len(query_tokens[idx]) == 3:
        tail_groups.append(query_tokens[idx])
        idx -= 1
    if tail_groups:
        lead_consumed = False
        if (
            idx >= 1
            and query_tokens[idx].isascii()
            and query_tokens[idx].isdigit()
            and 1 <= len(query_tokens[idx]) <= 3
        ):
            is_bare_tier_token = (
                query_tokens[idx] in ("4", "5", "6", "7", "8")
                and not _has_tier_hint(query_tokens[:idx])
                and not tail_groups[-1].startswith("0")
            )
            if not is_bare_tier_token:
                tail_groups.append(query_tokens[idx])
                idx -= 1
                lead_consumed = True
        if lead_consumed or len(tail_groups) >= 2:
            price_str = " ".join(reversed(tail_groups))
            parsed = parse_silver_input(price_str)
            if parsed is not None and parsed > 8:
                return " ".join(query_tokens[: idx + 1]), parsed

    # Fallback: single trailing numeric token (> 8 so bare tier 4..8 stays in the item query).
    single = parse_silver_input(query_tokens[-1])
    if single is not None and single > 8:
        return " ".join(query_tokens[:-1]), single

    return " ".join(query_tokens), None


def build_market_router(
    *,
    session_factory: async_sessionmaker[AsyncSession],
    event_bus: EventBus | None = None,
) -> Router:
    """Create router handling utility, market snapshot, and personal pause commands."""
    router = Router(name="market")

    async def _render_book_text(item_id: str, item_label: str) -> str:
        now = datetime.now(UTC)
        all_loc_ids = [loc_id for loc_id, _ in ALL_BOOK_CITIES]
        async with session_factory() as session:
            market_repo = MarketRepository(session)
            q1_book = await market_repo.get_top_of_book_batch(
                item_ids=[item_id],
                location_ids=all_loc_ids,
                now=now,
                max_age_hours=None,
                quality=1,
            )
            missing_locs = [
                loc_id
                for loc_id in all_loc_ids
                if (q1_row := q1_book.get((item_id, loc_id))) is None
                or q1_row.buy_price_max is None
                or q1_row.sell_price_min is None
            ]
            fallback_book = (
                await market_repo.get_top_of_book_batch(
                    item_ids=[item_id],
                    location_ids=missing_locs,
                    now=now,
                    max_age_hours=None,
                    quality=None,
                )
                if missing_locs
                else {}
            )

        rows: list[FormattedBookRow] = []
        for loc_id, city_name in ALL_BOOK_CITIES:
            q1_row = q1_book.get((item_id, loc_id))
            best_buy = q1_row.buy_price_max if q1_row is not None else None
            best_sell = q1_row.sell_price_min if q1_row is not None else None
            timestamps: list[datetime] = []
            if best_buy is not None and q1_row is not None and q1_row.buy_updated_at is not None:
                timestamps.append(q1_row.buy_updated_at)
            if best_sell is not None and q1_row is not None and q1_row.sell_updated_at is not None:
                timestamps.append(q1_row.sell_updated_at)

            used_fallback = False
            if best_buy is None or best_sell is None:
                fb_row = fallback_book.get((item_id, loc_id))
                if fb_row is not None:
                    if best_buy is None and fb_row.buy_price_max is not None:
                        best_buy = fb_row.buy_price_max
                        if fb_row.buy_updated_at is not None:
                            timestamps.append(fb_row.buy_updated_at)
                        used_fallback = True
                    if best_sell is None and fb_row.sell_price_min is not None:
                        best_sell = fb_row.sell_price_min
                        if fb_row.sell_updated_at is not None:
                            timestamps.append(fb_row.sell_updated_at)
                        used_fallback = True

            label = f"{city_name} [все кач.]" if used_fallback else city_name
            spread = (
                (best_sell - best_buy)
                if (not used_fallback and best_sell is not None and best_buy is not None)
                else None
            )
            rows.append(
                FormattedBookRow(
                    location_name=label,
                    best_buy=best_buy,
                    best_sell=best_sell,
                    spread=spread,
                    updated_at=_oldest_order_ts(timestamps),
                )
            )
        return format_orderbook_card(item_label=item_label, rows=rows, now=now)

    @router.message(Command("start", "help"))
    async def cmd_help(message: Message, state: FSMContext) -> None:
        await clear_input_state(state)
        await message.answer(HELP_TEXT, parse_mode="HTML")

    @router.message(Command("pause"))
    async def cmd_pause(message: Message, state: FSMContext) -> None:
        await clear_input_state(state)
        now = datetime.now(UTC)
        async with session_factory() as session:
            await TrackingRepository(session).set_chat_paused(chat_id=message.chat.id, is_paused=True, now=now)
            await session.commit()
        await message.answer("🔕 Уведомления для этого чата поставлены на паузу. Напиши /resume чтобы вернуть.")

    @router.message(Command("resume"))
    async def cmd_resume(message: Message, state: FSMContext) -> None:
        await clear_input_state(state)
        now = datetime.now(UTC)
        async with session_factory() as session:
            repo = TrackingRepository(session)
            await repo.set_chat_paused(chat_id=message.chat.id, is_paused=False, now=now)
            counts = await repo.count_by_status()
            await session.commit()
        outbid_count = counts.get("outbid", 0)
        if outbid_count > 0:
            await message.answer(
                f"🔔 Уведомления снова включены. Сейчас перебито <b>{outbid_count}</b> ордеров — "
                "карточки придут в течение минуты (или открой /orders).",
                parse_mode="HTML",
            )
        else:
            await message.answer("🔔 Уведомления для этого чата снова включены.")

    @router.message(Command("status"))
    async def cmd_status(message: Message, state: FSMContext) -> None:
        await clear_input_state(state)
        now = datetime.now(UTC)
        since_5m = now - timedelta(minutes=5)
        since_60m = now - timedelta(minutes=60)
        async with session_factory() as session:
            market_repo = MarketRepository(session)
            tracking_repo = TrackingRepository(session)
            stats = await market_repo.get_fast_status_stats(now=now)
            orders_5m_by_src = await market_repo.count_recent_orders_by_source(since=since_5m)
            orders_60m_by_src = await market_repo.count_recent_orders_by_source(since=since_60m)
            tracked_counts = await tracking_repo.count_by_status()
            hb_rows = await tracking_repo.list_heartbeats()
            is_paused = await tracking_repo.is_chat_paused(message.chat.id)

        orders_5m = sum(orders_5m_by_src.values())
        orders_60m = sum(orders_60m_by_src.values())
        heartbeats = [
            FormattedHeartbeat(
                client_label=h.client_label,
                last_endpoint=h.last_endpoint,
                last_seen_at=h.last_seen_at,
                total_requests=h.total_requests,
            )
            for h in hb_rows
        ]
        nats_connected = event_bus.is_connected if event_bus is not None else None
        text = format_status_card(
            active_orders=stats.active_orders,
            total_orders=stats.total_orders,
            orders_5m=orders_5m,
            orders_60m=orders_60m,
            latest_order_updated_at=stats.latest_order_updated_at,
            latest_gold_price=stats.latest_gold_price,
            tracked_counts=tracked_counts,
            heartbeats=heartbeats,
            is_paused=is_paused,
            now=now,
            orders_5m_by_source=orders_5m_by_src,
            orders_60m_by_source=orders_60m_by_src,
            nats_connected=nats_connected,
        )
        await message.answer(text, parse_mode="HTML")

    @router.message(Command("book"))
    async def cmd_book(message: Message, state: FSMContext) -> None:
        await clear_input_state(state)
        parts = (message.text or "").split(maxsplit=1)
        if len(parts) < 2 or not parts[1].strip():
            await message.answer(
                "Использование: <code>/book T5_RELIC</code> или <code>/book душа</code>", parse_mode="HTML"
            )
            return
        query = parts[1].strip()
        async with session_factory() as session:
            items = await CatalogRepository(session).search_items(query, limit=9)

        exact_match = next((it for it in items if it.unique_name.upper() == query.upper()), None)
        if exact_match is not None:
            item_id = exact_match.unique_name
            item_label = resolve_item_label(item_id, exact_match.name_ru, exact_match.name_en)
            await message.answer(await _render_book_text(item_id, item_label), parse_mode="HTML")
            return

        if len(items) > 1:
            truncated = len(items) > 8
            display_items = items[:8]
            candidates = [
                (it.unique_name, resolve_item_label(it.unique_name, it.name_ru, it.name_en)) for it in display_items
            ]
            btn_labels = [
                (idx, format_item_button_label(it.unique_name, it.name_ru, it.name_en))
                for idx, it in enumerate(display_items)
            ]
            prompt = "Нашёл несколько предметов, выбери нужный:"
            if truncated:
                prompt += "\n<i>Показаны первые 8 — уточни запрос (напр. 6.2)</i>"
            sent = await message.answer(
                prompt,
                parse_mode="HTML",
                reply_markup=build_book_items_keyboard(btn_labels),
            )
            data = await state.get_data()
            by_msg: dict[str, list[tuple[str, str]]] = {
                str(k): [tuple(p) for p in v] for k, v in dict(data.get("book_candidates_by_msg", {})).items()
            }
            sent_msg_id = getattr(sent, "message_id", None)
            if isinstance(sent_msg_id, int):
                by_msg[str(sent_msg_id)] = candidates
                while len(by_msg) > _MAX_BOOK_PICKERS:
                    oldest_key = next(iter(by_msg))
                    by_msg.pop(oldest_key, None)
            await state.update_data(book_candidates=candidates, book_candidates_by_msg=by_msg)
            return

        if items:
            item_id = items[0].unique_name
            item_label = resolve_item_label(item_id, items[0].name_ru, items[0].name_en)
        elif _RAW_ITEM_ID_RE.fullmatch(query):
            item_id = query.upper()
            item_label = item_id
        else:
            await message.answer("Ничего не нашёл в справочнике предметов.")
            return
        await message.answer(await _render_book_text(item_id, item_label), parse_mode="HTML")

    @router.callback_query(BookCB.filter())
    async def on_book_select(callback: CallbackQuery, callback_data: BookCB, state: FSMContext) -> None:
        data = await state.get_data()
        by_msg = dict(data.get("book_candidates_by_msg", {}))
        raw_candidates = None
        if callback.message is not None:
            raw_candidates = by_msg.get(str(callback.message.message_id))
        if raw_candidates is None and not by_msg:
            raw_candidates = data.get("book_candidates", [])
        candidates: list[tuple[str, str]] = [tuple(pair) for pair in (raw_candidates or [])]
        if not (0 <= callback_data.idx < len(candidates)):
            await callback.answer("Список устарел, повтори /book", show_alert=True)
            return
        item_id, item_label = candidates[callback_data.idx]
        text = await _render_book_text(item_id, item_label)
        if isinstance(callback.message, Message):
            try:
                await callback.message.edit_text(text, parse_mode="HTML", reply_markup=None)
            except TelegramBadRequest as exc:
                err = str(exc).lower()
                if "message is not modified" not in err and "message to edit not found" not in err:
                    raise
        elif callback.message is not None and callback.bot is not None:
            await callback.bot.send_message(callback.message.chat.id, text, parse_mode="HTML")
        await callback.answer()

    @router.message(Command("food"))
    async def cmd_food(message: Message, state: FSMContext) -> None:
        await clear_input_state(state)
        parts = (message.text or "").split(maxsplit=1)
        query = parts[1].strip() if len(parts) > 1 and parts[1].strip() else None
        async with session_factory() as session:
            math_service = MathService(
                market_repo=MarketRepository(session),
                math_repo=MathRepository(session),
                catalog_repo=CatalogRepository(session),
                tracking_repo=TrackingRepository(session),
            )
            result = await math_service.calculate_cooking(
                rrr_pct=Decimal("47.9"),
                tax=MarketTaxConfig(is_premium=True),
                query=query,
                limit=8,
            )

        sauces = [
            FormattedSauceRow(
                level=s.level,
                craft_cost=s.craft_cost,
                buy_cost=s.buy_cost,
                recommended_method=s.recommended_method,
            )
            for s in result.sauces
        ]
        dishes = [
            FormattedFoodRow(
                label=resolve_item_label(d.item_id, d.display_name_ru, d.display_name_en),
                item_id=d.item_id,
                unit_cost=d.unit_cost,
                best_sell_price=d.best_sell_price,
                best_sell_city=d.best_sell_location_name,
                profit_per_batch=d.profit_per_batch,
                roi_pct=str(d.roi_pct) if d.roi_pct is not None else None,
                silver_per_focus=str(d.silver_per_focus) if d.silver_per_focus is not None else None,
                amount_crafted=d.amount_crafted,
            )
            for d in result.dishes
        ]
        chosen_fillet = (
            str(result.fillet_analysis.chosen_fillet_price)
            if result.fillet_analysis.chosen_fillet_price is not None
            else None
        )
        text = format_food_card(
            query=query,
            rrr_pct=str(result.rrr_pct),
            chosen_fillet_price=chosen_fillet,
            sauces=sauces,
            dishes=dishes,
            total_recipes=result.total_recipes,
        )
        await message.answer(text, parse_mode="HTML")

    async def _render_ench_text(
        *,
        tier: int,
        slot: int,
        item_id: str | None,
        base_price: int | None,
        title: str,
    ) -> str:
        async with session_factory() as session:
            math_service = MathService(
                market_repo=MarketRepository(session),
                math_repo=MathRepository(session),
                catalog_repo=CatalogRepository(session),
                tracking_repo=TrackingRepository(session),
            )
            result = await math_service.calculate_enchant(
                tier=tier,
                artifact_count=slot,
                item_id=item_id,
                base_price=base_price,
                tax=MarketTaxConfig(is_premium=True),
            )

        steps = [
            FormattedEnchantStep(
                from_enchant=s.from_enchant,
                to_enchant=s.to_enchant,
                materials_cost=s.materials_cost,
                total_cost=s.total_cost,
                target_market_price=s.target_market_price,
                savings_vs_buying_target=s.savings_vs_buying_target,
                profit_vs_market=s.profit_vs_market,
            )
            for s in result.steps
        ]
        return format_enchant_card(
            title=title,
            tier=result.tier,
            artifact_count=result.artifact_count,
            rune_price=result.rune_quote.effective_buy_price,
            soul_price=result.soul_quote.effective_buy_price,
            relic_price=result.relic_quote.effective_buy_price,
            steps=steps,
        )

    @router.message(Command("ench"))
    async def cmd_ench(message: Message, state: FSMContext) -> None:
        await clear_input_state(state)
        parts = (message.text or "").split(maxsplit=1)
        if len(parts) < 2 or not parts[1].strip():
            await message.answer(
                "Использование:\n"
                "• <code>/ench 192 6 135000</code> (слот 96/192/288/384, тир, базовая цена)\n"
                "• <code>/ench демоническая броня 6</code>",
                parse_mode="HTML",
            )
            return

        tokens = parts[1].strip().split()
        slot: int | None = None
        tier: int = 6
        base_price: int | None = None
        item_id: str | None = None
        title = ""

        if tokens[0].isascii() and tokens[0].isdigit() and int(tokens[0]) in ENCHANT_SLOT_COUNTS:
            slot = int(tokens[0])
            if len(tokens) >= 2:
                raw_t = tokens[1].upper().lstrip("TТ")
                if raw_t.isascii() and raw_t.isdigit():
                    parsed_t = int(raw_t)
                    if not (4 <= parsed_t <= 8):
                        await message.answer(
                            "Зачарование поддерживается только для тиров <b>T4–T8</b>.", parse_mode="HTML"
                        )
                        return
                    tier = parsed_t
                else:
                    await message.answer(
                        "Некорректный тир. Укажи число от 4 до 8 (напр. <code>/ench 192 6</code>).", parse_mode="HTML"
                    )
                    return
            if len(tokens) >= 3:
                base_price = parse_silver_input(" ".join(tokens[2:]))
                if base_price is None:
                    await message.answer(
                        "Некорректная базовая цена. Пример: <code>/ench 192 6 135 000</code>",
                        parse_mode="HTML",
                    )
                    return
            title = f"Слот {slot}"
        else:
            search_query, base_price = _extract_ench_item_query_and_price(tokens)
            async with session_factory() as session:
                hits = await CatalogRepository(session).search_items(
                    search_query,
                    limit=50,
                    base_only=True,
                    min_tier=4,
                )
            deduped_hits: dict[str, tuple[str, int, int, str, str | None, str | None]] = {}
            for h in hits:
                if h.tier is None or not (4 <= h.tier <= 8):
                    continue
                base_id = h.unique_name.split("@", 1)[0]
                detected_slot = detect_enchant_slot(base_id)
                if detected_slot is None:
                    continue
                if base_id not in deduped_hits or h.enchant == 0:
                    deduped_hits[base_id] = (
                        base_id,
                        int(h.tier),
                        detected_slot,
                        resolve_item_label(base_id, h.name_ru, h.name_en),
                        h.name_ru,
                        h.name_en,
                    )
            enchantable = list(deduped_hits.values())
            if not enchantable:
                await message.answer(
                    "Не нашёл зачаровываемый предмет <b>T4–T8</b> (артефакты, рецепты и инструменты не зачаровываются). "
                    "Пример: <code>/ench 192 6 135 000</code>",
                    parse_mode="HTML",
                )
                return

            raw_query_base = search_query.strip().split("@", 1)[0].upper()
            exact = next((e for e in enchantable if e[0].upper() == raw_query_base), None)
            if exact is None and len(enchantable) > 1:
                truncated = len(enchantable) > 8
                display_items = enchantable[:8]
                candidates = [(e[0], e[1], e[2], e[3], base_price) for e in display_items]
                btn_labels = [(idx, format_item_button_label(e[0], e[4], e[5])) for idx, e in enumerate(display_items)]
                prompt = "Нашёл несколько зачаровываемых предметов, выбери нужный:"
                if truncated:
                    prompt += "\n<i>Показаны первые 8 — уточни запрос (напр. 6)</i>"
                sent = await message.answer(
                    prompt,
                    parse_mode="HTML",
                    reply_markup=build_ench_items_keyboard(btn_labels),
                )
                data = await state.get_data()
                by_msg: dict[str, list[list[object]]] = {
                    str(k): [list(p) for p in v] for k, v in dict(data.get("ench_candidates_by_msg", {})).items()
                }
                sent_msg_id = getattr(sent, "message_id", None)
                if isinstance(sent_msg_id, int):
                    by_msg[str(sent_msg_id)] = [list(c) for c in candidates]
                    while len(by_msg) > _MAX_BOOK_PICKERS:
                        oldest_key = next(iter(by_msg))
                        by_msg.pop(oldest_key, None)
                await state.update_data(ench_candidates=[list(c) for c in candidates], ench_candidates_by_msg=by_msg)
                return

            chosen = exact if exact is not None else enchantable[0]
            item_id, tier, slot, title = chosen[0], chosen[1], chosen[2], chosen[3]

        text = await _render_ench_text(tier=tier, slot=slot, item_id=item_id, base_price=base_price, title=title)
        await message.answer(text, parse_mode="HTML")

    @router.callback_query(EnchCB.filter())
    async def on_ench_select(callback: CallbackQuery, callback_data: EnchCB, state: FSMContext) -> None:
        data = await state.get_data()
        by_msg = dict(data.get("ench_candidates_by_msg", {}))
        raw_candidates = None
        if callback.message is not None:
            raw_candidates = by_msg.get(str(callback.message.message_id))
        if raw_candidates is None and not by_msg:
            raw_candidates = data.get("ench_candidates", [])
        candidates = list(raw_candidates or [])
        if not (0 <= callback_data.idx < len(candidates)):
            await callback.answer("Список устарел, повтори /ench", show_alert=True)
            return
        cand = candidates[callback_data.idx]
        item_id, tier, slot, title, base_price = str(cand[0]), int(cand[1]), int(cand[2]), str(cand[3]), cand[4]
        text = await _render_ench_text(
            tier=tier,
            slot=slot,
            item_id=item_id,
            base_price=int(base_price) if isinstance(base_price, int) else None,
            title=title,
        )
        if isinstance(callback.message, Message):
            try:
                await callback.message.edit_text(text, parse_mode="HTML", reply_markup=None)
            except TelegramBadRequest as exc:
                err = str(exc).lower()
                if "message is not modified" not in err and "message to edit not found" not in err:
                    raise
        elif callback.message is not None and callback.bot is not None:
            await callback.bot.send_message(callback.message.chat.id, text, parse_mode="HTML")
        await callback.answer()

    return router
