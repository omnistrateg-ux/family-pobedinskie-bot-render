from datetime import datetime, timezone
from decimal import Decimal

from family_finance.database import Ledger
from family_finance.openai_receipts import ReceiptItem
from family_finance.telegram_api import TelegramBot


def test_add_expense_and_summary(tmp_path):
    ledger = Ledger(tmp_path / "ledger.sqlite3")
    expense_id = ledger.add_expense(
        telegram_user_id=123,
        beneficiary="Марик",
        amount=Decimal("10890"),
        merchant="Триал-Спорт",
        category="спорт",
        status="confirmed",
    )

    assert expense_id == 1
    assert ledger.month_summary() == [("Марик", Decimal("10890"), 1)]


def test_invite_is_single_use_and_assigns_driver(tmp_path):
    ledger = Ledger(tmp_path / "ledger.sqlite3")
    ledger.create_invite("secret-code", created_by=1)

    assert ledger.redeem_invite(
        "secret-code", telegram_user_id=222, display_name="Водитель Вики"
    ) is True
    assert ledger.redeem_invite(
        "secret-code", telegram_user_id=333, display_name="Другой водитель"
    ) is False

    user = ledger.get_user(222)
    assert user is not None
    assert user.role == "driver"
    assert user.beneficiary is None
    assert user.active is True

    assert ledger.deactivate_user(222) is True
    assert ledger.get_user(222).active is False


def test_assistant_invite_is_single_use_and_assigns_role(tmp_path):
    ledger = Ledger(tmp_path / "ledger.sqlite3")
    ledger.create_invite("assistant-secret", created_by=1, role="assistant")

    assert ledger.redeem_invite(
        "assistant-secret", telegram_user_id=444, display_name="Кристина"
    ) is True
    assert ledger.redeem_invite(
        "assistant-secret", telegram_user_id=555, display_name="Другой пользователь"
    ) is False

    user = ledger.get_user(444)
    assert user is not None
    assert user.role == "assistant"


def test_assistant_keyboard_has_separate_sections():
    keyboard = TelegramBot.assistant_keyboard()
    labels = [button["text"] for row in keyboard["keyboard"] for button in row]

    assert labels[:6] == [
        "Семья",
        "Обучение",
        "Дача",
        "Красногорск",
        "Офис",
        "Сиделка",
    ]
    assert "Вика" not in labels
    assert "↩️ Возврат на карту" in labels


def test_beneficiary_is_read_from_photo_caption():
    assert TelegramBot.extract_beneficiary("Чек — Марик") == "Марик"
    assert TelegramBot.extract_beneficiary("для Вики") == "Вика"
    assert TelegramBot.extract_beneficiary("Егор, чек за спорт") == "Егор"
    assert TelegramBot.extract_beneficiary("без подписи") is None
    assert TelegramBot.extract_beneficiary("Вика и Егор") is None
    assert TelegramBot.extract_beneficiary("Автотранспорт — ТО") == "Автотранспорт"
    assert TelegramBot.extract_beneficiary("машина, замена масла") == "Автотранспорт"


def test_pending_beneficiary_can_be_consumed(tmp_path):
    ledger = Ledger(tmp_path / "ledger.sqlite3")
    key = "pending_beneficiary:222"
    ledger.set_setting(key, "Егор")
    assert ledger.get_setting(key) == "Егор"
    ledger.delete_setting(key)
    assert ledger.get_setting(key) is None


def test_owner_beneficiary_selection_requires_an_exact_button_value():
    assert TelegramBot.is_explicit_beneficiary_selection("Вика") is True
    assert TelegramBot.is_explicit_beneficiary_selection("Автотранспорт") is True
    assert TelegramBot.is_explicit_beneficiary_selection("Почему у Вики такой расход?") is False
    assert TelegramBot.is_explicit_beneficiary_selection("Машина опять дорого обошлась") is False


def test_pending_receipt_becomes_confirmed_after_beneficiary_choice(tmp_path):
    ledger = Ledger(tmp_path / "ledger.sqlite3")
    expense_id = ledger.add_expense(
        telegram_user_id=222,
        beneficiary="Не распределено",
        amount=Decimal("6450"),
        merchant="Пиццерия",
        status="pending",
    )

    ledger.update_beneficiary(expense_id, "Вика")
    expense = ledger.get_expense(expense_id)

    assert expense is not None
    assert expense.beneficiary == "Вика"
    assert expense.status == "confirmed"


def test_rejected_unallocated_receipt_is_recovered_for_follow_up(tmp_path):
    ledger = Ledger(tmp_path / "ledger.sqlite3")
    recoverable_id = ledger.add_expense(
        telegram_user_id=222,
        beneficiary="Не распределено",
        amount=Decimal("6450"),
        status="rejected",
    )
    ledger.add_expense(
        telegram_user_id=222,
        beneficiary="Не распределено",
        amount=None,
        status="rejected",
    )

    recovered = ledger.recover_unallocated_receipts()

    assert [expense.id for expense in recovered] == [recoverable_id]
    assert ledger.get_expense(recoverable_id).status == "pending"


def test_persistent_selection_keyboard():
    keyboard = TelegramBot.selection_keyboard()
    labels = [button["text"] for row in keyboard["keyboard"] for button in row]
    assert labels == [
        "🧾 Новый чек",
        "ℹ️ Помощь",
    ]
    assert keyboard["is_persistent"] is True


def test_owner_keyboard_has_private_cabinet_button():
    owner_keyboard = TelegramBot.selection_keyboard(owner=True)
    owner_home = TelegramBot.owner_home_keyboard()
    owner_labels = [
        button["text"] for row in owner_home["inline_keyboard"] for button in row
    ]
    driver_keyboard = TelegramBot.selection_keyboard(owner=False)
    driver_labels = [
        button["text"] for row in driver_keyboard["keyboard"] for button in row
    ]

    assert owner_keyboard == {"remove_keyboard": True}
    assert owner_labels == ["📊 Расходы", "💬 Вопрос"]
    assert "📊 Расходы" not in driver_labels
    assert "💬 Вопрос" not in driver_labels


def test_new_receipt_choices_are_inline():
    keyboard = TelegramBot.new_receipt_keyboard()
    labels = [
        button["text"] for row in keyboard["inline_keyboard"] for button in row
    ]

    assert labels == [
        "Вика",
        "Марик",
        "Егор",
        "Несколько детей",
        "Автотранспорт",
        "Личное",
    ]


def test_vehicle_choices_and_caption_aliases():
    keyboard = TelegramBot.vehicle_keyboard()
    labels = [
        button["text"] for row in keyboard["inline_keyboard"] for button in row
    ]

    assert labels == [
        "Infiniti",
        "Mercedes",
        "Tank",
        "Cayenne",
        "Macan",
        "Lamborghini",
        "Бусик",
    ]
    assert TelegramBot.extract_vehicle("Мойка для Инфинити") == "Infiniti"
    assert TelegramBot.extract_vehicle("топливо Mercedes") == "Mercedes"
    assert TelegramBot.extract_vehicle("мойка бусика") == "Бусик"


def test_mercedes_payment_choices_and_caption_aliases():
    keyboard = TelegramBot.payment_method_keyboard()
    labels = [
        button["text"] for row in keyboard["inline_keyboard"] for button in row
    ]

    assert labels == ["💳 Личная оплата", "🏢 Безнал по договору"]
    assert TelegramBot.extract_payment_method("Мойка Mercedes, безнал") == "company_contract"
    assert TelegramBot.extract_payment_method("Оплачено лично") == "personal"


def test_autotransport_receipt_waits_for_vehicle(tmp_path):
    ledger = Ledger(tmp_path / "ledger.sqlite3")
    expense_id = ledger.add_expense(
        telegram_user_id=222,
        beneficiary="Не распределено",
        amount=Decimal("1500"),
        category="автотранспорт",
        status="pending",
    )

    ledger.update_beneficiary(expense_id, "Автотранспорт")
    pending = ledger.get_expense(expense_id)
    assert pending.status == "pending"
    assert pending.vehicle is None

    ledger.update_vehicle(expense_id, "Tank")
    confirmed = ledger.get_expense(expense_id)
    assert confirmed.status == "confirmed"
    assert confirmed.vehicle == "Tank"
    assert ledger.finance_question_context(receipt_id=expense_id)[0]["vehicle"] == "Tank"


def test_mercedes_receipt_waits_for_payment_and_company_cost_is_separate(tmp_path):
    ledger = Ledger(tmp_path / "ledger.sqlite3")
    company_id = ledger.add_expense(
        telegram_user_id=222,
        beneficiary="Автотранспорт",
        amount=Decimal("2500"),
        category="автотранспорт",
        status="pending",
        created_at="2026-12-10T12:00:00+03:00",
    )
    ledger.update_vehicle(company_id, "Mercedes")
    assert ledger.get_expense(company_id).status == "pending"

    ledger.update_payment_method(company_id, "company_contract")
    company = ledger.get_expense(company_id)
    assert company.status == "confirmed"
    assert company.payment_method == "company_contract"

    ledger.add_expense(
        telegram_user_id=222,
        beneficiary="Автотранспорт",
        amount=Decimal("1000"),
        category="автотранспорт",
        vehicle="Mercedes",
        payment_method="personal",
        status="confirmed",
        created_at="2026-12-11T12:00:00+03:00",
    )
    _, family_total, family_count = ledger.report(
        start_iso="2026-12-01T00:00:00+03:00",
        end_iso="2027-01-01T00:00:00+03:00",
    )
    company_rows, company_total = ledger.company_contract_report(
        start_iso="2026-12-01T00:00:00+03:00",
        end_iso="2027-01-01T00:00:00+03:00",
    )
    assert family_total == Decimal("1000")
    assert family_count == 1
    assert [row.id for row in company_rows] == [company_id]
    assert company_total == Decimal("2500")


def test_receipt_items_are_available_to_owner_questions(tmp_path):
    ledger = Ledger(tmp_path / "ledger.sqlite3")
    ledger.upsert_user(
        telegram_user_id=333,
        role="driver",
        display_name="Роман",
        beneficiary=None,
    )
    expense_id = ledger.add_expense(
        telegram_user_id=333,
        beneficiary="Марик",
        amount=Decimal("350"),
        merchant="Булочная",
        status="confirmed",
        receipt_path="receipts/example.jpg",
    )
    ledger.replace_receipt_items(
        expense_id,
        [
            ReceiptItem(
                name="Круассан",
                quantity=Decimal("2"),
                unit_price=Decimal("175"),
                total=Decimal("350"),
            )
        ],
    )

    items = ledger.receipt_items(expense_id)
    context = ledger.finance_question_context(receipt_id=expense_id)

    assert items[0].name == "Круассан"
    assert items[0].quantity == Decimal("2")
    assert context[0]["sender"] == "Роман"
    assert context[0]["items"][0]["total"] == "350"
    assert ledger.expenses_missing_receipt_items() == []


def test_owner_can_reference_receipt_in_reply():
    message = {
        "text": "Почему такие траты?",
        "reply_to_message": {"caption": "✅ Принято. Новый чек №84."},
    }

    assert TelegramBot.referenced_receipt_id(message) == 84
    assert (
        TelegramBot.sender_question_from_text(
            "Спроси у Романа, почему такие траты?"
        )
        == "почему такие траты?"
    )


def test_owner_can_reference_receipt_in_natural_russian():
    assert TelegramBot.receipt_id_from_text("Покажи чек номер 4 от Романа") == 4
    assert TelegramBot.receipt_id_from_text("Найди чек Романа номер 4") == 4
    assert TelegramBot.receipt_id_from_text("Что было в чеке номер четыре?") == 4
    assert TelegramBot.receipt_id_from_text("Расшифруй чек №104") == 104
    assert TelegramBot.asks_to_show_receipt("Покажи чек номер четыре") is True
    assert TelegramBot.asks_to_show_receipt("Почему в чеке №4 такая сумма?") is False
    assert TelegramBot.asks_about_receipt_problem("Что он делает не так?") is True
    assert TelegramBot.asks_about_receipt_problem("Почему чек отклонён?") is True


def test_rejected_receipt_keeps_exact_reason(tmp_path):
    ledger = Ledger(tmp_path / "ledger.sqlite3")
    expense_id = ledger.add_expense(
        telegram_user_id=222,
        beneficiary="Автотранспорт",
        rejection_reason="не удалось прочитать итоговую сумму",
        status="rejected",
    )

    expense = ledger.get_expense(expense_id)

    assert expense is not None
    assert expense.rejection_reason == "не удалось прочитать итоговую сумму"


def test_owner_messages_are_remembered_and_included_in_context(tmp_path):
    ledger = Ledger(tmp_path / "ledger.sqlite3")
    ledger.add_owner_message(
        telegram_user_id=1,
        text="У нас банковские слипы тоже считаются чеками",
        is_instruction=True,
    )
    ledger.add_owner_message(
        telegram_user_id=1,
        text="Сколько было за месяц?",
    )

    memory = ledger.owner_message_context()
    context = ledger.finance_question_context()

    assert [row["text"] for row in memory] == [
        "У нас банковские слипы тоже считаются чеками",
        "Сколько было за месяц?",
    ]
    assert ledger.owner_instructions() == [
        "У нас банковские слипы тоже считаются чеками"
    ]
    assert [row["record_type"] for row in context] == [
        "owner_message",
        "owner_message",
    ]


def test_owner_memory_skips_buttons_and_detects_rules():
    assert TelegramBot.should_remember_owner_text("📊 Расходы") is False
    assert TelegramBot.should_remember_owner_text("Это был чек Александра") is True
    assert TelegramBot.owner_text_is_instruction(
        "У нас банковские слипы тоже считаются чеками"
    ) is True
    assert TelegramBot.owner_text_is_instruction("Сколько было за месяц?") is False


def test_owner_memory_is_not_counted_as_period_accounting_data():
    memory_only = [
        {
            "record_type": "owner_message",
            "text": "Банковские слипы тоже считаются чеками",
        }
    ]
    with_expense = [*memory_only, {"record_type": "expense", "amount": "100"}]

    assert TelegramBot.context_has_accounting_records(memory_only) is False
    assert TelegramBot.context_has_accounting_records(with_expense) is True


def test_today_question_uses_moscow_calendar_date():
    now_utc = datetime(2026, 12, 13, 22, 30, tzinfo=timezone.utc)
    start, end, label = TelegramBot.question_period_bounds(
        "Сегодня 14.12, а ты показываешь 13.12", now=now_utc
    )

    assert start.isoformat() == "2026-12-14T00:00:00+03:00"
    assert end.isoformat() == "2026-12-15T00:00:00+03:00"
    assert label == "сегодня, 14.12.2026"


def test_named_month_question_uses_full_calendar_month():
    now = datetime(2026, 12, 14, 10, 0, tzinfo=timezone.utc)
    start, end, label = TelegramBot.question_period_bounds(
        "Сиделка за ноябрь сколько потратили?", now=now
    )

    assert start.isoformat() == "2026-11-01T00:00:00+03:00"
    assert end.isoformat() == "2026-12-01T00:00:00+03:00"
    assert label == "11.2026"


def test_previous_month_question_uses_previous_calendar_month():
    now = datetime(2026, 12, 14, 10, 0, tzinfo=timezone.utc)
    start, end, label = TelegramBot.question_period_bounds(
        "Расходы за прошлый месяц", now=now
    )

    assert start.isoformat() == "2026-11-01T00:00:00+03:00"
    assert end.isoformat() == "2026-12-01T00:00:00+03:00"
    assert label == "11.2026"


def test_finance_context_filters_dates_across_timezones(tmp_path):
    ledger = Ledger(tmp_path / "ledger.sqlite3")
    included = ledger.add_expense(
        telegram_user_id=222,
        beneficiary="Личное",
        amount=Decimal("100"),
        status="confirmed",
        created_at="2026-12-13T23:30:00+00:00",
    )
    ledger.add_expense(
        telegram_user_id=222,
        beneficiary="Личное",
        amount=Decimal("200"),
        status="confirmed",
        created_at="2026-12-13T20:00:00+03:00",
    )

    context = ledger.finance_question_context(
        start_iso="2026-12-14T00:00:00+03:00",
        end_iso="2026-12-15T00:00:00+03:00",
    )

    assert [
        row["receipt_id"]
        for row in context
        if row.get("record_type") == "expense"
    ] == [included]


def test_finance_context_includes_reliable_expense_summary(tmp_path):
    ledger = Ledger(tmp_path / "ledger.sqlite3")
    ledger.upsert_user(
        telegram_user_id=444,
        role="assistant",
        display_name="Кристина",
        beneficiary=None,
    )
    ledger.add_expense(
        telegram_user_id=444,
        beneficiary="Сиделка",
        amount=Decimal("2500"),
        category="сиделка",
        status="confirmed",
        created_at="2026-11-02T12:00:00+03:00",
    )
    ledger.add_expense(
        telegram_user_id=444,
        beneficiary="Сиделка",
        amount=Decimal("5000"),
        category="сиделка",
        status="confirmed",
        created_at="2026-11-03T12:00:00+03:00",
    )

    context = ledger.finance_question_context(
        start_iso="2026-11-01T00:00:00+03:00",
        end_iso="2026-12-01T00:00:00+03:00",
    )
    summary = context[0]

    assert summary["record_type"] == "expense_summary"
    assert summary["personal_expense_total"] == "7500"
    assert summary["by_beneficiary"] == [
        {"name": "Сиделка", "total": "7500", "count": 2}
    ]


def test_report_filters_driver_period_and_confirmed_receipts(tmp_path):
    ledger = Ledger(tmp_path / "ledger.sqlite3")
    ledger.upsert_user(
        telegram_user_id=222,
        role="driver",
        display_name="Александр",
        beneficiary=None,
    )
    ledger.upsert_user(
        telegram_user_id=333,
        role="driver",
        display_name="Роман",
        beneficiary=None,
    )
    first = ledger.add_expense(
        telegram_user_id=222,
        beneficiary="Вика",
        amount=Decimal("100.50"),
        receipt_group="receipt-a",
        status="confirmed",
    )
    second = ledger.add_expense(
        telegram_user_id=222,
        beneficiary="Марик",
        amount=Decimal("200"),
        receipt_group="receipt-b",
        status="confirmed",
    )
    ledger.add_expense(
        telegram_user_id=333,
        beneficiary="Егор",
        amount=Decimal("999"),
        receipt_group="receipt-c",
        status="confirmed",
    )
    ledger.add_expense(
        telegram_user_id=222,
        beneficiary="Егор",
        amount=Decimal("777"),
        receipt_group="receipt-d",
        status="rejected",
    )
    with ledger.connect() as connection:
        connection.execute(
            "UPDATE expenses SET created_at = '2026-12-10T12:00:00+03:00' "
            "WHERE id IN (?, ?)",
            (first, second),
        )

    expenses, total, count = ledger.report(
        start_iso="2026-12-01T00:00:00+03:00",
        end_iso="2027-01-01T00:00:00+03:00",
        telegram_user_id=222,
    )

    assert [expense.id for expense in expenses] == [second, first]
    assert total == Decimal("300.50")
    assert count == 2


def test_assistant_balance_and_partial_refund(tmp_path):
    ledger = Ledger(tmp_path / "ledger.sqlite3")
    ledger.upsert_user(
        telegram_user_id=444,
        role="assistant",
        display_name="Помощник",
        beneficiary=None,
    )
    ledger.add_cash_movement(
        telegram_user_id=444,
        kind="transfer",
        amount=Decimal("10000"),
    )
    ledger.add_cash_movement(
        telegram_user_id=444,
        kind="accounting",
        amount=Decimal("5000"),
    )
    expense_id = ledger.add_expense(
        telegram_user_id=444,
        beneficiary="Вика",
        amount=Decimal("3000"),
        status="confirmed",
    )

    assert ledger.assistant_balance(444) == Decimal("12000")

    ledger.add_refund(
        telegram_user_id=444,
        expense_id=expense_id,
        amount=Decimal("1000"),
    )
    expense = ledger.get_expense(expense_id)

    assert expense is not None
    assert expense.refunded == Decimal("1000")
    assert expense.net_amount == Decimal("2000")
    assert ledger.assistant_balance(444) == Decimal("13000")


def test_assistant_balance_starts_from_latest_opening_snapshot(tmp_path):
    ledger = Ledger(tmp_path / "ledger.sqlite3")
    ledger.upsert_user(
        telegram_user_id=444,
        role="assistant",
        display_name="Помощник",
        beneficiary=None,
    )
    ledger.add_cash_movement(
        telegram_user_id=444,
        kind="accounting",
        amount=Decimal("1000"),
        created_at="2026-11-01T12:00:00+03:00",
    )
    ledger.add_expense(
        telegram_user_id=444,
        beneficiary="Семья",
        amount=Decimal("750"),
        status="confirmed",
        created_at="2026-11-15T12:00:00+03:00",
    )
    ledger.add_cash_movement(
        telegram_user_id=444,
        kind="opening_balance",
        amount=Decimal("250"),
        created_at="2026-12-01T12:00:00+03:00",
    )
    ledger.add_cash_movement(
        telegram_user_id=444,
        kind="transfer",
        amount=Decimal("1000"),
        created_at="2026-12-01T12:00:00+03:00",
    )
    ledger.add_expense(
        telegram_user_id=444,
        beneficiary="Семья",
        amount=Decimal("200"),
        status="confirmed",
        created_at="2026-12-01T12:00:00+03:00",
    )

    assert ledger.assistant_balance(444) == Decimal("1050")


def test_owner_question_context_includes_assistant_cash_movements(tmp_path):
    ledger = Ledger(tmp_path / "ledger.sqlite3")
    ledger.upsert_user(
        telegram_user_id=444,
        role="assistant",
        display_name="Помощник",
        beneficiary=None,
    )
    ledger.add_cash_movement(
        telegram_user_id=444,
        kind="transfer",
        amount=Decimal("200000"),
        created_at="2026-12-06T12:00:00+03:00",
    )
    ledger.add_cash_movement(
        telegram_user_id=444,
        kind="transfer",
        amount=Decimal("200000"),
        created_at="2026-12-11T12:00:00+03:00",
    )

    context = ledger.finance_question_context()
    transfers = [
        row
        for row in context
        if row.get("record_type") == "cash_movement"
        and row.get("kind") == "transfer"
    ]

    assert [row["amount"] for row in transfers] == ["200000", "200000"]


def test_full_refund_removes_expense_from_report(tmp_path):
    ledger = Ledger(tmp_path / "ledger.sqlite3")
    ledger.upsert_user(
        telegram_user_id=444,
        role="assistant",
        display_name="Помощник",
        beneficiary=None,
    )
    expense_id = ledger.add_expense(
        telegram_user_id=444,
        beneficiary="Личное",
        amount=Decimal("2500"),
        status="confirmed",
    )
    ledger.add_refund(
        telegram_user_id=444,
        expense_id=expense_id,
        amount=Decimal("2500"),
    )

    expenses, total, count = ledger.report(
        start_iso="2000-01-01T00:00:00+03:00",
        end_iso="2100-01-01T00:00:00+03:00",
        telegram_user_id=444,
    )

    assert expenses == []
    assert total == Decimal("0")
    assert count == 0


def test_assistant_report_import_is_idempotent(tmp_path):
    ledger = Ledger(tmp_path / "ledger.sqlite3")
    ledger.upsert_user(
        telegram_user_id=444,
        role="assistant",
        display_name="Помощник",
        beneficiary=None,
    )

    first_income = ledger.import_cash_movement(
        source_key="income-1",
        source_name="assistant-december-2026",
        source_row=2,
        created_at="2026-12-01T12:00:00+03:00",
        telegram_user_id=444,
        kind="opening_balance",
        amount=Decimal("1000"),
        note="остаток",
    )
    duplicate_income = ledger.import_cash_movement(
        source_key="income-1",
        source_name="assistant-december-2026",
        source_row=2,
        created_at="2026-12-01T12:00:00+03:00",
        telegram_user_id=444,
        kind="opening_balance",
        amount=Decimal("1000"),
        note="остаток",
    )
    expense = ledger.import_expense(
        source_key="expense-1",
        source_name="assistant-december-2026",
        source_row=3,
        created_at="2026-12-01T12:00:00+03:00",
        telegram_user_id=444,
        beneficiary="Семья",
        amount=Decimal("250"),
        note="покупка",
    )

    assert first_income is not None
    assert duplicate_income is None
    assert expense is not None
    assert ledger.assistant_balance(444) == Decimal("750")

