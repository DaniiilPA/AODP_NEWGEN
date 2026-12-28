import uuid
from datetime import UTC, datetime, timedelta

from app.core.tg_formatting import (
    MAX_TG_MESSAGE_LEN,
    FormattedBookRow,
    FormattedCompetitor,
    FormattedEnchantStep,
    FormattedFoodRow,
    FormattedHeartbeat,
    FormattedSauceRow,
    FormattedTrackedOrder,
    clamp_message,
    format_enchant_card,
    format_food_card,
    format_item_button_label,
    format_item_tag,
    format_order_button_label,
    format_order_detail,
    format_orderbook_card,
    format_orders_menu,
    format_orders_page,
    format_outbid_card,
    format_resolved_fallback,
    format_silver,
    format_status_card,
    parse_silver_input,
    resolve_city_name,
    resolve_item_label,
)
from app.workers.tg.callbacks import AlertActionCB, OrderItemCB, OrdersNavCB
from app.workers.tg.keyboards import build_order_detail_keyboard, build_orders_menu_keyboard, build_outbid_keyboard


def test_format_silver_and_resolvers() -> None:
    assert format_silver(2465) == "2 465"
    assert format_silver(1234567) == "1 234 567"
    assert resolve_city_name("0007") == "Thetford"
    assert resolve_city_name("3008") == "Martlock"
    assert resolve_city_name("9999", "Custom Town") == "Custom Town"
    assert resolve_city_name("9999", None) == "9999"
    assert resolve_item_label("T5_SOUL", "Душа знатока", "Adept's Soul") == "Душа знатока (T5_SOUL)"
    assert resolve_item_label("T5_SOUL", None, "Adept's Soul") == "Adept's Soul (T5_SOUL)"
    assert resolve_item_label("T5_SOUL") == "T5_SOUL"


def test_format_outbid_card_first_vs_repeat_and_html_escape() -> None:
    comps = [FormattedCompetitor(unit_price=2465 - i, amount=100 + i, diff=15 - i, quality=1) for i in range(6)]
    first = format_outbid_card(
        item_id="T5_SOUL",
        item_label="Душа <Тест> (T5_SOUL)",
        location_name="Martlock",
        auction_type="request",
        quality=1,
        character_name="Alt<1>",
        my_price=2450,
        outbid_count=1,
        total_competitors_count=7,
        total_competitors_amount=900,
        competitors=comps,
        source="aodp_nats",
    )
    assert "Martlock · BUY" in first
    assert "Душа &lt;Тест&gt;" in first
    assert "Alt&lt;1&gt;" in first
    assert "Перебито уже" not in first
    assert "…и ещё 2 ордеров" in first
    assert "AODP NATS" in first
    assert len(first) <= MAX_TG_MESSAGE_LEN

    repeat = format_outbid_card(
        item_id="T5_SOUL",
        item_label="T5_SOUL",
        location_name="Martlock",
        auction_type="offer",
        quality=3,
        character_name=None,
        my_price=2450,
        outbid_count=3,
        total_competitors_count=1,
        total_competitors_amount=10,
        competitors=[FormattedCompetitor(unit_price=2449, amount=10, diff=1, quality=3)],
        source="my_client",
    )
    assert "Перебито уже <b>3</b> раз" in repeat
    assert "Ордера ниже тебя" in repeat
    assert "(-1)" in repeat
    assert "Мой клиент" in repeat


def test_clamp_message_avoids_broken_html_tags() -> None:
    raw = "<b>hello <code>" + ("abcdefg " * 60) + "</code></b>"
    clamped = clamp_message(raw, max_len=200)
    assert len(clamped) <= 200
    assert "<i>…(обрезано)</i>" in clamped
    assert clamped.count("<b>") == clamped.count("</b>")
    assert clamped.count("<code>") == clamped.count("</code>")

    # Verify competitor quality tag & age appear when applicable.
    now = datetime(2026, 12, 22, 2, 0, tzinfo=UTC)
    card = format_outbid_card(
        item_id="T6_SWORD",
        item_label="T6_SWORD",
        location_name="Martlock",
        auction_type="offer",
        quality=2,
        character_name=None,
        my_price=1000,
        outbid_count=1,
        total_competitors_count=1,
        total_competitors_amount=1,
        competitors=[
            FormattedCompetitor(unit_price=999, amount=1, diff=1, quality=4, updated_at=now - timedelta(minutes=5))
        ],
        source="aodp_nats",
        now=now,
    )
    assert "[Q4]" in card and "5м назад" in card


def test_resolved_fallback_and_auxiliary_cards() -> None:
    assert "2 466" in format_resolved_fallback(reason="repriced", new_price=2466)
    assert "Выкинут" in format_resolved_fallback(reason="ignored")
    assert "Удалён" in format_resolved_fallback(reason="deleted")
    assert "Конкурент исчез" in format_resolved_fallback(reason="competitor_gone")
    assert "Скрыто" in format_resolved_fallback(reason="dismissed")
    assert "Закрыто" in format_resolved_fallback(reason="closed")

    sample = FormattedTrackedOrder(
        item_id="T6_RUNE",
        item_label="Руна (T6_RUNE)",
        location_name="Martlock",
        auction_type="request",
        quality=1,
        my_price=2450,
        my_amount=50,
        character_name="CraftAlt",
        status="outbid",
        outbid_count=2,
        last_notified_price=2455,
    )
    page = format_orders_page(
        title="Перебитые",
        orders=[sample],
        page=0,
        total_pages=2,
        group_by_city=True,
    )
    assert "Martlock" in page and "×2" in page and "Стр. 1 / 2" in page
    assert "Нет ордеров" in format_orders_page(title="Пусто", orders=[], page=0, total_pages=1)

    detail = format_order_detail(sample)
    assert "CraftAlt" in detail and "2 455" in detail

    book = format_orderbook_card(
        item_label="T6_RUNE",
        rows=[
            FormattedBookRow(
                location_name="Martlock",
                best_buy=2450,
                best_sell=2600,
                spread=150,
                updated_at=None,
            )
        ],
    )
    assert "2 450" in book and "2 600" in book and "спред 150" in book

    now = datetime(2026, 12, 22, 2, 0, tzinfo=UTC)
    status_text = format_status_card(
        active_orders=100,
        total_orders=120,
        orders_5m=10,
        orders_60m=50,
        latest_order_updated_at=now - timedelta(seconds=30),
        latest_gold_price=6200,
        tracked_counts={"active": 5, "outbid": 2, "ignored": 1},
        heartbeats=[
            FormattedHeartbeat(
                client_label="daniil",
                last_endpoint="marketorders.ingest",
                last_seen_at=now - timedelta(minutes=3),
                total_requests=42,
            )
        ],
        is_paused=True,
        now=now,
        orders_5m_by_source={"aodp_nats": 8, "my_client": 2},
        orders_60m_by_source={"aodp_nats": 40, "my_client": 10},
        nats_connected=True,
    )
    assert (
        "НА ПАУЗЕ" in status_text
        and "daniil" in status_text
        and "3м назад" in status_text
        and "6 200" in status_text
        and "Подключён" in status_text
        and "AODP NATS: 8/40" in status_text
    )

    from app.core.tg_formatting import format_ignored_list

    assert "пуст" in format_ignored_list([])
    ig_text = format_ignored_list([("Руна (T4_RUNE)", "Martlock", "T4_RUNE"), ("Душа", "", "T5_SOUL")])
    assert "Martlock" in ig_text and "Все города" in ig_text


def test_outbid_keyboard_has_no_mute_button_and_compact_callbacks() -> None:
    tid = uuid.uuid4()
    kb = build_outbid_keyboard(tracked_id=tid, auction_type="request", suggested_reprice=2466)
    all_buttons = [btn for row in kb.inline_keyboard for btn in row]
    texts = [btn.text.lower() for btn in all_buttons]
    assert not any("мьют" in t or "mute" in t for t in texts)
    assert any("2 466" in btn.text for btn in all_buttons)
    assert any(btn.text == "👌 Скрыть до нового перебития" for btn in all_buttons)
    assert any(btn.callback_data == AlertActionCB(action="ak", tid=tid.hex, price=0).pack() for btn in all_buttons)
    assert all(btn.callback_data is not None and len(btn.callback_data.encode("utf-8")) <= 64 for btn in all_buttons)

    assert len(AlertActionCB(action="r1", tid=tid.hex, price=999_999_999).pack().encode("utf-8")) <= 64
    assert len(OrdersNavCB(view="city", loc="3008", page=99).pack().encode("utf-8")) <= 64
    assert len(OrderItemCB(action="igi", tid=tid.hex).pack().encode("utf-8")) <= 64


def test_order_button_label_age_and_detail_keyboard_by_status() -> None:
    btn = format_order_button_label(
        status="outbid",
        auction_type="request",
        item_label="Очень длинное название редкого артефакта (T8_ARTIFACT_LONG)",
        my_price=1234567,
        max_len=40,
    )
    assert len(btn) <= 40
    assert btn.startswith("🔴 BUY ")
    assert btn.endswith("(1 234 567)")

    now = datetime(2026, 12, 22, 12, 0, tzinfo=UTC)
    book = format_orderbook_card(
        item_label="T6_RUNE",
        rows=[
            FormattedBookRow(
                location_name="Martlock [все кач.]",
                best_buy=1000,
                best_sell=1200,
                spread=200,
                updated_at=now - timedelta(minutes=5),
            )
        ],
        now=now,
    )
    assert "Martlock [все кач.]" in book and "5м назад" in book

    tid = uuid.uuid4()
    done_btns = [
        b.text for row in build_order_detail_keyboard(tracked_id=tid, status="done").inline_keyboard for b in row
    ]
    assert done_btns == ["⬅️ К списку"]

    ig_btns = [
        b.text for row in build_order_detail_keyboard(tracked_id=tid, status="ignored").inline_keyboard for b in row
    ]
    assert "▶️ Вернуть в отслежку" in ig_btns
    assert "✏️ Изменить цену" not in ig_btns
    assert "❌ Не отслеживать" not in ig_btns

    act_btns = [
        b.text for row in build_order_detail_keyboard(tracked_id=tid, status="active").inline_keyboard for b in row
    ]
    assert "✏️ Изменить цену" in act_btns
    assert "❌ Не отслеживать" in act_btns
    assert "🚫 Игнорить в городе" in act_btns
    assert "🚫 Игнорить везде" in act_btns
    assert "▶️ Вернуть в отслежку" not in act_btns

    # Back button preserves city/page context.
    kb_back = build_order_detail_keyboard(
        tracked_id=tid, status="active", back_view="city", back_loc="3008", back_page=2
    )
    back_cb = kb_back.inline_keyboard[-1][0].callback_data or ""
    assert "city:3008:2" in back_cb

    # Tier/enchant prefix appears at front of button labels & quality tag in orders page.
    assert format_item_tag("T6_ARMOR_PLATE_HELL@3") == "T6.3"
    assert format_item_tag("T5_RELIC") == "T5"
    assert format_item_tag("UNIQUE_ITEM") == ""
    ench_btn = format_item_button_label("T6_ARMOR_PLATE_HELL@3", "Демоническая броня мастера")
    assert ench_btn.startswith("T6.3 ") and len(ench_btn) <= 40

    ord_btn = format_order_button_label(
        status="outbid",
        auction_type="request",
        item_label="Демоническая броня мастера (T6_ARMOR_PLATE_HELL@3)",
        my_price=738769,
        item_id="T6_ARMOR_PLATE_HELL@3",
        max_len=40,
    )
    assert ord_btn.startswith("🔴 BUY T6.3 ") and ord_btn.endswith("(738 769)") and len(ord_btn) <= 40

    q_sample = FormattedTrackedOrder(
        item_id="T6_RUNE",
        item_label="Руна (T6_RUNE)",
        location_name="Martlock",
        auction_type="offer",
        quality=4,
        my_price=5000,
        my_amount=1,
        character_name=None,
        status="active",
        outbid_count=0,
        last_notified_price=None,
    )
    assert "[Q4]" in format_orders_page(title="Martlock", orders=[q_sample], page=0, total_pages=1)


def test_format_orders_menu_and_keyboard_counts() -> None:
    empty_menu = format_orders_menu(
        active_count=0,
        outbid_count=0,
        ignored_count=1,
        active_orders=[],
    )
    assert "Active: 0 · 🔴 Outbid: 0 · 🚫 Ignored: 1" in empty_menu
    assert "Активных ордеров нет." in empty_menu

    orders = [
        FormattedTrackedOrder(
            item_id="T6_ARMOR_PLATE_HELL@3",
            item_label="Демоническая броня (T6_ARMOR_PLATE_HELL@3)",
            location_name="Martlock",
            auction_type="request",
            quality=3,
            my_price=120000,
            my_amount=2,
            character_name="Trader<1>",
            status="outbid",
            outbid_count=2,
            last_notified_price=120010,
        ),
        FormattedTrackedOrder(
            item_id="T6_RUNE",
            item_label="Руна (T6_RUNE)",
            location_name="Fort Sterling",
            auction_type="offer",
            quality=1,
            my_price=150,
            my_amount=50,
            character_name="Main",
            status="active",
            outbid_count=0,
            last_notified_price=None,
        ),
    ]
    menu = format_orders_menu(
        active_count=1,
        outbid_count=1,
        ignored_count=0,
        active_orders=orders,
        total_active_orders=5,
    )
    assert "📍 Martlock" in menu
    assert "🔴 <b>BUY</b> T6.3 Демоническая броня [Q3] [Trader&lt;1&gt;] — <code>120 000</code>" in menu
    assert "→ <code>120 010</code> (×2)" in menu
    assert "📍 Fort Sterling" in menu
    assert "🟢 <b>SELL</b> T6 Руна [Main] — <code>150</code>" in menu
    assert "…и ещё 3" in menu

    kb = build_orders_menu_keyboard(
        outbid_count=1,
        active_total_count=5,
        city_counts={"3008": 3, "4002": 2},
    )
    btn_texts = [b.text for row in kb.inline_keyboard for b in row]
    assert "🔴 Перебитые (1)" in btn_texts
    assert "📋 Все активные (5)" in btn_texts
    assert "Martlock (3)" in btn_texts
    assert "Fort Sterling (2)" in btn_texts
    assert "Lymhurst" in btn_texts
    assert kb.inline_keyboard[0][1].callback_data == OrdersNavCB(view="all", loc="", page=0).pack()


def test_dismissed_outbid_renders_orange_icon_and_note() -> None:
    dismissed = FormattedTrackedOrder(
        item_id="T6_SWORD",
        item_label="Меч (T6_SWORD)",
        location_name="Martlock",
        auction_type="offer",
        quality=1,
        my_price=150000,
        my_amount=2,
        character_name="Main",
        status="outbid",
        outbid_count=1,
        last_notified_price=130000,
        alert_dismissed=True,
    )
    menu = format_orders_menu(active_count=0, outbid_count=1, ignored_count=0, active_orders=[dismissed])
    assert "🟠 <b>SELL</b> T6 Меч" in menu
    page = format_orders_page(title="Martlock", orders=[dismissed], page=0, total_pages=1)
    assert "🟠 <b>SELL</b>" in page
    detail = format_order_detail(dismissed)
    assert detail.startswith("🟠 ") and "(алерт скрыт)" in detail
    btn = format_order_button_label(
        status="outbid",
        auction_type="offer",
        item_label="Меч (T6_SWORD)",
        my_price=150000,
        item_id="T6_SWORD",
        alert_dismissed=True,
    )
    assert btn.startswith("🟠 SELL ")


def test_format_food_and_enchant_cards_escape_html() -> None:
    food = format_food_card(
        query="<script>омлет</script>",
        rrr_pct="47.9",
        chosen_fillet_price="210.00",
        sauces=[FormattedSauceRow(level=1, craft_cost=3500, buy_cost=4100, recommended_method="craft")],
        dishes=[
            FormattedFoodRow(
                label="Авалонский омлет (T7_MEAL_OMELETTE_AVALON@2)",
                item_id="T7_MEAL_OMELETTE_AVALON@2",
                unit_cost=77_283,
                best_sell_price=125_000,
                best_sell_city="Caerleon",
                profit_per_batch=395_918,
                roi_pct="51.23",
                silver_per_focus="371.75",
                amount_crafted=10,
            ),
            FormattedFoodRow(
                label="Жареный судак (T5_MEAL_ROAST_FISH)",
                item_id="T5_MEAL_ROAST_FISH",
                unit_cost=12_000,
                best_sell_price=15_000,
                best_sell_city="Lymhurst",
                profit_per_batch=2_025,
                roi_pct="16.88",
                silver_per_focus=None,
                amount_crafted=1,
            ),
        ],
    )
    assert "<script>" not in food
    assert "&lt;script&gt;омлет&lt;/script&gt;" in food
    assert "Соус .1" in food and "крафт" in food
    assert "371.75/фок" in food
    assert "(×10)" in food and "(×1)" in food
    assert "батч 10 шт." not in food
    assert "профит батча" in food
    assert "<code>210</code>" in food

    food_thousands = format_food_card(
        query=None,
        rrr_pct="47.9",
        chosen_fillet_price="1250.50",
        sauces=[],
        dishes=[],
        total_recipes=0,
    )
    assert "<code>1 250.50</code>" in food_thousands

    from app.core.tg_formatting import parse_silver_input as core_parse
    from app.workers.tg.fsm import parse_silver_input as fsm_parse

    assert fsm_parse is core_parse
    assert core_parse(None) is None
    assert core_parse("+1000") is None
    assert core_parse("١٢٣") is None
    assert core_parse("9" * 5000) is None
    assert core_parse("135 000") == 135_000

    ench = format_enchant_card(
        title="<b>Броня</b>",
        tier=6,
        artifact_count=192,
        rune_price=100,
        soul_price=250,
        relic_price=1000,
        steps=[
            FormattedEnchantStep(
                from_enchant=0,
                to_enchant=1,
                materials_cost=19_200,
                total_cost=119_200,
                target_market_price=145_000,
                savings_vs_buying_target=25_800,
                profit_vs_market=16_375,
            )
        ],
    )
    assert "&lt;b&gt;Броня&lt;/b&gt;" in ench
    assert "Слот: <b>192</b> арт." in ench
    assert ".0→.1" in ench and "+25 800" in ench and "профит <b>+16 375</b>" in ench


def test_parse_silver_input_variants() -> None:
    assert parse_silver_input("135 000") == 135_000
    assert parse_silver_input("1 250 000") == 1_250_000
    assert parse_silver_input("135,000") == 135_000
    assert parse_silver_input("135_000") == 135_000
    assert parse_silver_input("0") is None
    assert parse_silver_input("-50") is None
    assert parse_silver_input("abc") is None
    assert parse_silver_input("9999999999999999999999") is None
