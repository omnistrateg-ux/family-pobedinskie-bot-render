import asyncio
import io
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from threading import Barrier
from unittest.mock import AsyncMock

import pytest

from family_finance.config import Settings
from family_finance.database import Ledger
from family_finance.telegram_api import TelegramBot
from tools import import_assistant_report_json as importer


@pytest.fixture
def bot(tmp_path):
    path = tmp_path / "test.sqlite3"
    ledger = Ledger(path)
    ledger.upsert_user(
        telegram_user_id=2, role="assistant", display_name="Test", beneficiary=None
    )
    instance = TelegramBot(Settings("test", 1, None, "test", path, tmp_path), ledger)
    instance.send_message = AsyncMock()
    instance.api = AsyncMock()
    yield instance
    asyncio.run(instance.close())


def send(bot, mid, text, chat=2):
    message = {"message_id": mid, "chat": {"id": chat}, "from": {"id": 2}, "text": text}
    asyncio.run(bot.handle_update({"message": message}))


def expense(ledger):
    return ledger.add_expense(
        telegram_user_id=2, beneficiary="Офис", amount=Decimal(500), status="confirmed"
    )


def test_manual_expense_replay_and_identical_new_commands(bot):
    command = "/expense 100 Вика"
    send(bot, 1, command)
    bot.ledger = Ledger(bot.ledger.path)
    send(bot, 1, command)
    assert bot.ledger.assistant_balance(2) == -100
    send(bot, 2, command)
    send(bot, 1, command, chat=-100)
    assert bot.ledger.report(start_iso="2000-01-01", end_iso="2100-01-01")[1:] == (300, 3)


@pytest.mark.parametrize("button", ["💳 Получила перевод", "🏢 Взяла из бухгалтерии"])
def test_income_replay_does_not_consume_next_selection(bot, button):
    for _ in range(2):
        send(bot, 1, button)
        send(bot, 2, "100")
        bot.ledger = Ledger(bot.ledger.path)
    assert bot.ledger.assistant_balance(2) == 100
    assert bot.ledger.get_setting("pending_cash_kind:2") is None
    send(bot, 3, button)
    send(bot, 2, "100")
    send(bot, 4, "100")
    assert bot.ledger.assistant_balance(2) == 200


def test_income_rollback_preserves_selection_and_allows_retry(bot):
    send(bot, 1, "💳 Получила перевод")
    with bot.ledger.connect() as conn:
        conn.execute(
            "CREATE TRIGGER fail BEFORE INSERT ON cash_movements "
            "BEGIN SELECT RAISE(ABORT, 'test'); END"
        )
    with pytest.raises(sqlite3.IntegrityError):
        send(bot, 2, "100")
    assert bot.ledger.get_setting("pending_cash_kind:2") == "transfer"
    assert not bot.ledger.finance_event_seen("message:2:2")
    with bot.ledger.connect() as conn:
        conn.execute("DROP TRIGGER fail")
    send(bot, 2, "100")
    assert bot.ledger.assistant_balance(2) == 100


def test_refund_replay_after_failed_reply_and_restart(bot):
    receipt = expense(bot.ledger)
    callback = {
        "id": "request", "from": {"id": 2}, "message": {"chat": {"id": 2}},
        "data": f"refund:{receipt}",
    }
    asyncio.run(bot.handle_callback(callback))
    bot.send_message.side_effect = RuntimeError("reply failed")
    with pytest.raises(RuntimeError, match="reply failed"):
        send(bot, 1, "100")
    bot.ledger = Ledger(bot.ledger.path)
    bot.send_message.side_effect = None
    asyncio.run(bot.handle_callback(callback))
    send(bot, 1, "100")
    assert bot.ledger.get_setting("pending_refund_expense:2") is None
    assert bot.ledger.get_expense(receipt).refunded == 100
    assert bot.ledger.assistant_balance(2) == -400
    asyncio.run(bot.handle_callback(dict(callback, id="second")))
    send(bot, 2, "450")
    assert bot.ledger.get_setting("pending_refund_expense:2") == str(receipt)
    send(bot, 3, "100")
    assert bot.ledger.get_expense(receipt).refunded == 200


def test_concurrent_refunds_cannot_exceed_receipt(bot):
    receipt = expense(bot.ledger)
    ready = Barrier(2, timeout=5)

    def refund():
        ledger = Ledger(bot.ledger.path)
        ready.wait()
        try:
            ledger.add_refund(telegram_user_id=2, expense_id=receipt, amount=Decimal(400))
        except ValueError as error:
            assert "больше остатка" in str(error)
            return False
        return True

    with ThreadPoolExecutor(2) as pool:
        futures = [pool.submit(refund) for _ in range(2)]
        assert sum(f.result(timeout=10) for f in futures) == 1
    assert bot.ledger.get_expense(receipt).refunded == 400
    assert bot.ledger.assistant_balance(2) == -100


def test_concurrent_manual_replays(bot):
    ready = Barrier(4, timeout=5)

    def write():
        ready.wait()
        return bot.ledger.add_expense(
            telegram_user_id=2, beneficiary="Вика", amount=Decimal(100),
            status="confirmed", event_key="message:2:1",
        )

    with ThreadPoolExecutor(4) as pool:
        futures = [pool.submit(write) for _ in range(4)]
        assert sum(f.result() is not None for f in futures) == 1
    assert bot.ledger.assistant_balance(2) == -100


@pytest.mark.parametrize("income", [True, False])
def test_import_matches_old_keys_and_preserves_real_repetitions(bot, monkeypatch, income):
    ledger = bot.ledger
    monkeypatch.setattr(importer, "load_settings", lambda: bot.settings)
    write = ledger.import_cash_movement if income else ledger.import_expense
    fields = {"kind": "transfer"} if income else {"beneficiary": "Офис"}
    write(
        source_key="legacy-hash", source_name="report", source_row=1,
        telegram_user_id=2, created_at="2026-01-01", amount=Decimal(100), note=None, **fields,
    )

    def load(amounts):
        rows = [
            dict(date="2026-01-01", source_row=i, amount=value, **fields)
            for i, value in enumerate(amounts, 1)
        ]
        rows[-1]["note"] = ""
        payload = {
            "assistant_id": 2,
            "source_name": "report",
            "incomes" if income else "expenses": rows,
        }
        monkeypatch.setattr(importer.sys, "stdin", io.StringIO(json.dumps(payload)))
        importer.main()

    load(["100.00"])
    assert ledger.assistant_balance(2) == (100 if income else -100)
    load([100, "100.00"])
    load(["100.0", 100])
    assert ledger.assistant_balance(2) == (200 if income else -200)


def test_rejected_refund_cannot_be_replayed_as_income(bot):
    receipt = expense(bot.ledger)
    bot.ledger.set_setting("pending_refund_expense:2", str(receipt))
    send(bot, 10, "600")
    assert bot.ledger.get_setting("pending_refund_expense:2") == str(receipt)
    send(bot, 11, "100")
    send(bot, 12, "💳 Получила перевод")
    bot.ledger = Ledger(bot.ledger.path)
    send(bot, 10, "600")
    assert bot.ledger.assistant_balance(2) == -400
    assert bot.ledger.get_setting("pending_cash_kind:2") == "transfer"
    send(bot, 13, "600")
    assert bot.ledger.assistant_balance(2) == 200


@pytest.mark.parametrize("command", ["/expense", "/expense@family_bot"])
def test_manual_command_during_income_preserves_pending_operation(bot, command):
    send(bot, 1, "💳 Получила перевод")
    send(bot, 2, f"{command} 250 Вика")
    send(bot, 2, f"{command} 250 Вика")
    assert bot.ledger.assistant_balance(2) == -250
    assert bot.ledger.get_setting("pending_cash_kind:2") == "transfer"
    send(bot, 3, "1 000,50 ₽")
    assert bot.ledger.assistant_balance(2) == Decimal("750.50")


@pytest.mark.parametrize("text", ["чек 123", "/unknown 100", "-100", "100.001", "100 и 200"])
def test_mixed_text_does_not_create_income(bot, text):
    send(bot, 1, "💳 Получила перевод")
    send(bot, 2, text)
    assert bot.ledger.assistant_balance(2) == 0
    assert bot.ledger.get_setting("pending_cash_kind:2") == "transfer"


@pytest.mark.parametrize("income", [True, False])
def test_import_preserves_extra_dimension_and_repeated_rows(bot, monkeypatch, income):
    monkeypatch.setattr(importer, "load_settings", lambda: bot.settings)
    rows = []
    for i, label in enumerate(["a", "b", "b"], 1):
        fields = dict(kind="transfer", beneficiary=label) if income else dict(
            kind=label, beneficiary="Вика"
        )
        rows.append(dict(date="2026-01-01", amount=100, source_row=i, **fields))

    def load(records):
        payload = {
            "assistant_id": 2, "source_name": "report",
            "incomes" if income else "expenses": records,
        }
        monkeypatch.setattr(importer.sys, "stdin", io.StringIO(json.dumps(payload)))
        importer.main()

    load(rows[:1])
    load(rows)
    load([dict(row, amount="100.00") for row in reversed(rows)])
    assert bot.ledger.assistant_balance(2) == (300 if income else -300)


def test_import_migrates_old_kind_hash_and_restores_missing_row(bot, monkeypatch):
    ledger = bot.ledger
    rows = [
        dict(date="2026-01-01", amount=100, beneficiary="Вика", kind=kind, source_row=i)
        for i, kind in enumerate(["a", "b", "b"], 1)
    ]
    # The previous importer skipped the first b, then accepted its second occurrence.
    for row, occurrence in [(rows[0], 0), (rows[2], 1)]:
        ledger.import_expense(
            source_key=importer.source_key("report", 2, "expense", row, occurrence, legacy=True),
            source_name="report", source_row=row["source_row"], telegram_user_id=2,
            created_at=row["date"], beneficiary="Вика", amount=Decimal(100), note=None,
        )
    with ledger.connect() as connection:
        connection.execute("ALTER TABLE imported_records DROP COLUMN extra_identity")
    monkeypatch.setattr(importer, "load_settings", lambda: bot.settings)
    for _ in range(2):
        payload = dict(
            assistant_id=2, source_name="report",
            expenses=[dict(row, amount="100.00") for row in rows],
        )
        monkeypatch.setattr(importer.sys, "stdin", io.StringIO(json.dumps(payload)))
        importer.main()
        assert ledger.assistant_balance(2) == -300


def test_switch_income_to_refund_and_back(bot):
    receipt = expense(bot.ledger)
    callback = {
        "id": "refund-selection", "from": {"id": 2}, "message": {"chat": {"id": 2}},
        "data": f"refund:{receipt}",
    }
    send(bot, 1, "💳 Получила перевод")
    send(bot, 2, "↩️ Возврат на карту")
    assert bot.ledger.get_setting("pending_cash_kind:2") is None
    asyncio.run(bot.handle_callback(callback))
    send(bot, 3, "100")
    assert bot.ledger.get_expense(receipt).refunded == 100
    asyncio.run(bot.handle_callback(dict(callback, id="second")))
    send(bot, 4, "🏢 Взяла из бухгалтерии")
    asyncio.run(bot.handle_callback(dict(callback, id="second")))
    assert bot.ledger.get_setting("pending_refund_expense:2") is None
    send(bot, 5, "150")
    summary = bot.ledger.assistant_summary(2, "2000-01-01", "2100-01-01")
    assert (summary["transfer"], summary["refund"], summary["accounting"]) == (0, 100, 150)
    assert summary["balance"] == -250


def test_conflicting_legacy_selection_requires_new_choice(bot):
    bot.ledger.set_setting("pending_cash_kind:2", "transfer")
    bot.ledger.set_setting("pending_refund_expense:2", str(expense(bot.ledger)))
    send(bot, 1, "100")
    assert bot.ledger.assistant_balance(2) == -500
    send(bot, 2, "💳 Получила перевод")
    send(bot, 3, "100")
    assert bot.ledger.assistant_balance(2) == -400
    assert bot.ledger.get_setting("pending_refund_expense:2") is None


@pytest.mark.parametrize("value", ["-500", "0", "NaN", "Infinity", "100.999", "92233720368547758.08"])
def test_invalid_manual_amount_does_not_change_balance(bot, value):
    send(bot, 1, f"/expense {value} Вика")
    assert "положительную сумму" in bot.send_message.await_args.args[1]
    with pytest.raises(ValueError):
        bot.ledger.add_expense(
            telegram_user_id=2, beneficiary="Вика", amount=Decimal(value), status="confirmed"
        )
    assert bot.ledger.assistant_balance(2) == 0
    assert bot.ledger.get_expense(1) is None


@pytest.mark.parametrize("bad", [
    {"amount": "-5"}, {"amount": "NaN"}, {"amount": "0.001"},
    {"date": "01.12.2026"}, {"date": "2026-02-29"}, {"date": "2026-12-01T25:00"},
])
def test_bad_import_row_prevents_partial_report(bot, monkeypatch, bad):
    monkeypatch.setattr(importer, "load_settings", lambda: bot.settings)
    record = dict(amount="100.50", date="2026-01-01T10:00:00+03:00", source_row=1)
    payload = dict(
        assistant_id=2, source_name="report",
        incomes=[dict(record, kind="transfer")],
        expenses=[dict(record, beneficiary="Офис", source_row=2) | bad],
    )
    monkeypatch.setattr(importer.sys, "stdin", io.StringIO(json.dumps(payload)))
    with pytest.raises(ValueError, match="строка 2"):
        importer.main()
    assert bot.ledger.assistant_balance(2) == 0
    with bot.ledger.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM imported_records").fetchone()[0] == 0


def test_report_shows_net_expense_after_partial_refund(bot):
    from datetime import datetime

    receipt = expense(bot.ledger)
    bot.ledger.add_refund(telegram_user_id=2, expense_id=receipt, amount=Decimal("100.01"))
    asyncio.run(bot.send_owner_report(
        1, "2", datetime(2000, 1, 1), datetime(2100, 1, 1), "Всё время", show_receipts=True,
    ))
    text = bot.send_message.await_args.args[1]
    assert text.count("399.99 ₽") == 2
    assert "500.00 ₽" not in text


def test_help_is_not_saved_in_owner_memory():
    assert not TelegramBot.should_remember_owner_text("ℹ️ Помощь")


def test_summary_uses_moscow_month_and_all_participants(bot, monkeypatch):
    from datetime import datetime
    from family_finance import database

    class December(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 12, 5, tzinfo=tz)

    monkeypatch.setattr(database, "datetime", December)
    bot.ledger.upsert_user(telegram_user_id=3, role="driver", display_name="Test", beneficiary=None)
    for sender, date in [(2, "2026-11-30T21:00:00Z"), (3, "2026-12-01"), (3, "2026-12-31T21:00:00Z")]:
        bot.ledger.add_expense(
            telegram_user_id=sender, amount=Decimal(100), status="confirmed",
            beneficiary="Вика", created_at=date,
        )
    asyncio.run(bot.handle_summary(1))
    text = bot.send_message.await_args.args[1]
    assert "всех участников" in text and "Итого: 200.00 ₽" in text
    assert bot.ledger.report(
        start_iso="2026-12-01T00:00:00+03:00", end_iso="2027-01-01T00:00:00+03:00",
        drivers_only=True,
    )[1:] == (100, 1)


def test_empty_refund_picker_cancels_pending_income(bot):
    send(bot, 1, "💳 Получила перевод")
    send(bot, 2, "↩️ Возврат на карту")
    assert bot.ledger.get_setting("pending_cash_kind:2") is None
    send(bot, 3, "100")
    assert bot.ledger.assistant_balance(2) == 0


def test_fractional_kopecks_never_change_refunds_or_income(bot):
    receipt = expense(bot.ledger)
    with pytest.raises(ValueError):
        bot.ledger.add_refund(telegram_user_id=2, expense_id=receipt, amount=Decimal("3.456"))
    with pytest.raises(ValueError):
        bot.ledger.add_cash_movement(telegram_user_id=2, kind="transfer", amount=Decimal("0.001"))
    assert bot.ledger.assistant_balance(2) == -500
    assert bot.ledger.get_expense(receipt).refunded == 0


def test_invalid_recognized_amount_leaves_selection_and_balance(bot, monkeypatch):
    from family_finance.local_receipts import LocalReceiptData

    monkeypatch.setattr(
        "family_finance.telegram_api.recognize_receipt_locally",
        AsyncMock(return_value=LocalReceiptData(Decimal("100.999"), "Test", "Test", "")),
    )
    bot.ledger.set_setting("pending_beneficiary:2", "Офис")
    bot.api.return_value = {"file_path": "test.jpg"}
    bot.client.get = AsyncMock()
    bot.client.get.return_value.content = b"test"
    from unittest.mock import Mock
    bot.client.get.return_value.raise_for_status = Mock()
    bot.send_photo = AsyncMock()
    asyncio.run(bot.handle_photo({
        "message_id": 11, "chat": {"id": 2}, "from": {"id": 2},
        "caption": "Обед", "photo": [{"file_id": "test"}],
    }))
    assert bot.ledger.get_expense(1).status == "rejected"
    assert bot.ledger.get_setting("pending_beneficiary:2") == "Офис"
    assert bot.ledger.assistant_balance(2) == 0


@pytest.mark.parametrize("opening", ["0", "-1500.25"])
def test_import_opening_balance_and_moscow_timestamp(bot, monkeypatch, opening):
    monkeypatch.setattr(importer, "load_settings", lambda: bot.settings)
    report = dict(
        assistant_id=2, source_name="november",
        incomes=[
            dict(kind="opening_balance", amount=opening, date="2026-11-30", source_row=1),
            dict(kind="transfer", amount=200, date="2026-11-30T23:59", source_row=2),
        ],
        expenses=[
            dict(beneficiary="Офис", amount=50, date="2026-11-30T22:00", source_row=3),
            dict(beneficiary="Офис", amount=20, date="2026-11-30T22:00Z", source_row=4),
        ],
    )
    for _ in range(2):
        monkeypatch.setattr(importer.sys, "stdin", io.StringIO(json.dumps(report)))
        importer.main()
    summary = bot.ledger.assistant_summary(2, "2026-11-01T00:00+03:00", "2026-12-01T00:00+03:00")
    assert summary["spent"] == 50
    assert summary["opening"] == 0
    assert summary["adjustment"] == Decimal(opening)
    assert summary["transfer"] == 200
    assert summary["balance"] == Decimal(opening) + 130


@pytest.mark.parametrize("kind, amount", [("перевод", 500), ("transfer", 0), ("accounting", -50)])
def test_bad_income_rejected_before_first_row(bot, monkeypatch, kind, amount):
    monkeypatch.setattr(importer, "load_settings", lambda: bot.settings)
    report = dict(assistant_id=2, source_name="report", incomes=[
        dict(kind="transfer", amount=100, date="2026-01-01", source_row=1),
        dict(kind=kind, amount=amount, date="2026-01-02", source_row=2),
    ])
    monkeypatch.setattr(importer.sys, "stdin", io.StringIO(json.dumps(report)))
    with pytest.raises(ValueError, match="строка 2"):
        importer.main()
    assert bot.ledger.assistant_balance(2) == 0


@pytest.mark.parametrize("refund", [False, True])
def test_assistant_can_navigate_while_waiting_for_amount(bot, refund):
    receipt = expense(bot.ledger)
    if refund:
        bot.ledger.set_setting("pending_refund_expense:2", str(receipt))
    else:
        send(bot, 1, "💳 Получила перевод")
    send(bot, 2, "💰 Мой остаток")
    assert "Текущий остаток" in bot.send_message.await_args.args[1]
    send(bot, 3, "ℹ️ Помощь")
    assert "Введите сумму" not in bot.send_message.await_args.args[1]
    send(bot, 4, "Сиделка")
    assert bot.ledger.get_setting("pending_beneficiary:2") == "Сиделка"
    assert bot.ledger.get_setting("pending_cash_kind:2") is None
    assert bot.ledger.get_setting("pending_refund_expense:2") is None
    send(bot, 5, "💳 Получила перевод")
    send(bot, 4, "Сиделка")
    assert bot.ledger.get_setting("pending_cash_kind:2") == "transfer"
    assert bot.ledger.assistant_balance(2) == -500


def test_inactive_assistant_cannot_select_refund(bot):
    receipt = expense(bot.ledger)
    bot.ledger.deactivate_user(2)
    asyncio.run(bot.handle_callback({
        "id": "stale", "from": {"id": 2}, "message": {"chat": {"id": 2}},
        "data": f"refund:{receipt}",
    }))
    assert bot.ledger.get_setting("pending_refund_expense:2") is None
    assert not bot.ledger.finance_event_seen("callback:stale")
    bot.send_message.assert_not_awaited()


@pytest.mark.parametrize("refund", ["100.01", "500"])
def test_receipt_card_explains_net_expense(bot, refund):
    receipt = expense(bot.ledger)
    bot.ledger.add_refund(telegram_user_id=2, expense_id=receipt, amount=Decimal(refund))
    asyncio.run(bot.send_owner_receipt(1, receipt))
    text = bot.send_message.await_args_list[0].args[1]
    assert "Сумма: 500.00 ₽" in text
    assert f"Возвращено: {Decimal(refund):.2f} ₽" in text
    assert f"Итого расходом: {500 - Decimal(refund):.2f} ₽" in text


def test_large_aggregates_remain_exact(bot):
    ledger = bot.ledger
    amount = Decimal("92233720368547758.07")
    for _ in range(2):
        ledger.add_expense(
            telegram_user_id=2, beneficiary="Офис", amount=amount, status="confirmed"
        )
    period = dict(start_iso="2000-01-01", end_iso="2100-01-01")
    assert ledger.report(**period)[1:] == (amount * 2, 2)
    assert ledger.month_summary() == [("Офис", amount * 2, 2)]
    assert ledger.assistant_balance(2) == -amount * 2
    for _ in range(2):
        ledger.add_cash_movement(telegram_user_id=2, kind="transfer", amount=amount)
    summary = ledger.assistant_summary(2, **period)
    assert summary["transfer"] == summary["spent"] == amount * 2
    assert summary["balance"] == 0
    context = ledger.finance_question_context(**period, limit=1)
    movement = next(row for row in context if row["record_type"] == "cash_movement_summary")
    assert Decimal(movement["total"]) == amount * 2


def test_custom_period_uses_moscow_midnight(bot):
    bot.send_owner_report = AsyncMock()
    asyncio.run(bot.handle_custom_period(1, 1, "01.12.2026–13.12.2026", "all"))
    start, end = bot.send_owner_report.await_args.args[2:4]
    assert start.isoformat() == "2026-12-01T00:00:00+03:00"
    assert end.isoformat() == "2026-12-14T00:00:00+03:00"


def test_old_import_dates_migrate_once_and_keep_deduplication(bot):
    ledger = bot.ledger
    fields = dict(source_name="old", telegram_user_id=2, amount=Decimal(100), note=None)
    ledger.import_cash_movement(
        source_key="opening", source_row=1, created_at="2026-11-30T22:00",
        kind="opening_balance", **fields,
    )
    ledger.import_expense(
        source_key="expense", source_row=2, created_at="2026-11-30T23:59",
        beneficiary="Офис", **fields,
    )
    with ledger.connect() as conn:
        conn.execute("DELETE FROM settings WHERE key='import_dates_moscow_v1'")
        conn.execute("UPDATE expenses SET created_at='2026-11-30T23:59'")
        conn.execute("UPDATE cash_movements SET created_at='2026-11-30T22:00'")
    for _ in range(2):
        ledger = Ledger(ledger.path)
        summary = ledger.assistant_summary(2, "2026-11-01T00:00+03:00", "2026-12-01T00:00+03:00")
        assert summary["spent"] == summary["adjustment"] == 100
        assert ledger.import_expense(
            source_key="expense", source_row=2, created_at="2026-11-30T23:59",
            beneficiary="Офис", **fields,
        ) is None


def test_receipt_dates_use_moscow_across_month_boundary(bot):
    receipt = bot.ledger.add_expense(
        telegram_user_id=2, beneficiary="Автотранспорт", amount=Decimal(100),
        vehicle="Mercedes", payment_method="company_contract", status="confirmed",
        created_at="2026-11-30T21:30:00Z",
    )
    asyncio.run(bot.send_owner_receipt(1, receipt))
    assert "01.12.2026 00:30" in bot.send_message.await_args_list[0].args[1]
    assert bot.ledger.finance_question_context()[0]["available_months"][0]["month"] == "2026-12"


@pytest.mark.parametrize("action", ["owner:panel", "owner:ask", "/summary", "Сколько за месяц?"])
def test_owner_can_exit_custom_period(bot, action):
    bot.ledger.set_setting("owner_custom_target:1", "all")
    bot.send_owner_panel = AsyncMock()
    bot.handle_owner_finance_question = AsyncMock()
    if action.startswith("owner:"):
        asyncio.run(bot.handle_callback({
            "from": {"id": 1}, "message": {"chat": {"id": 1}}, "id": "test", "data": action,
        }))
    else:
        asyncio.run(bot.handle_update({"message": {
            "message_id": 1, "from": {"id": 1}, "chat": {"id": 1}, "text": action,
        }}))
    assert bot.ledger.get_setting("owner_custom_target:1") is None


@pytest.mark.parametrize("old_mode", ["owner:ask", "owner:ask_sender:5", "owner:ask_receipt:5"])
def test_period_never_goes_to_an_unfinished_question(bot, old_mode):
    bot.send_owner_report = AsyncMock()
    bot.handle_owner_finance_question = AsyncMock()
    bot.relay_owner_question_to_sender = AsyncMock()
    for data in (old_mode, "owner:custom:all"):
        asyncio.run(bot.handle_callback({
            "from": {"id": 1}, "message": {"chat": {"id": 1}}, "id": data, "data": data,
        }))
    asyncio.run(bot.handle_update({"message": {
        "message_id": 1, "from": {"id": 1}, "chat": {"id": 1}, "text": "01.12.2026–13.12.2026",
    }}))
    bot.send_owner_report.assert_awaited_once()
    bot.handle_owner_finance_question.assert_not_awaited()
    bot.relay_owner_question_to_sender.assert_not_awaited()


@pytest.mark.parametrize("refund", [100, 500])
def test_assistant_cash_flow_and_net_expense_context(bot, refund):
    ledger = bot.ledger
    ledger.add_cash_movement(telegram_user_id=2, kind="transfer", amount=Decimal(1000))
    receipt = expense(ledger)
    ledger.add_refund(telegram_user_id=2, expense_id=receipt, amount=Decimal(refund))
    summary = ledger.assistant_summary(2, "2000-01-01", "2100-01-01")
    assert summary["spent"] == 500
    assert summary["transfer"] - summary["spent"] + summary["refund"] == summary["balance"]
    context = ledger.finance_question_context(receipt_id=receipt)[0]
    assert Decimal(context["gross_amount"]) == 500
    assert Decimal(context["refunded"]) == refund
    assert Decimal(context["amount"]) == 500 - refund


def test_period_balances_use_snapshots_as_replacements(bot):
    ledger = bot.ledger
    for date, kind, value in [
        ("2026-11-30", "transfer", 300),
        ("2026-12-01", "opening_balance", 1000),
        ("2026-12-02", "transfer", 200),
        ("2026-12-03", "opening_balance", 500),
        ("2026-12-04", "accounting", 100),
        ("2026-12-05", "opening_balance", 800),
    ]:
        ledger.add_cash_movement(
            telegram_user_id=2, kind=kind, amount=Decimal(value), created_at=date
        )
    summary = ledger.assistant_summary(2, "2026-12-01", "2026-12-05")
    assert summary["opening"] == 1000
    assert summary["adjustment"] == -700
    assert summary["closing"] == 600
    assert summary["balance"] == 800


def test_ai_balance_and_gross_totals_ignore_detail_limit(bot):
    ledger = bot.ledger
    ledger.add_cash_movement(
        telegram_user_id=2, kind="opening_balance", amount=Decimal(1200), created_at="2025-01-01"
    )
    ledger.add_cash_movement(
        telegram_user_id=2, kind="opening_balance", amount=Decimal(1000), created_at="2026-01-01"
    )
    for refund in [500, 100]:
        ledger.add_refund(telegram_user_id=2, expense_id=expense(ledger), amount=Decimal(refund))
    for limit in [0, 1, 500]:
        context = ledger.finance_question_context(limit=limit)
        assert context[0]["receipt_amounts_by_sender"] == [{
            "sender_telegram_id": 2, "sender": "Test", "gross_amount": "1000", "refunded": "600"
        }]
        balance = next(r for r in context if r["record_type"] == "assistant_balance")
        assert balance["current"] == "600"


def test_day_before_yesterday_crosses_year_boundary():
    from datetime import datetime
    from zoneinfo import ZoneInfo

    now = datetime(2027, 1, 1, 12, tzinfo=ZoneInfo("Europe/Moscow"))
    start, end, label = TelegramBot.question_period_bounds("Сколько позавчера?", now=now)
    assert start.isoformat() == "2026-12-30T00:00:00+03:00"
    assert end.isoformat() == "2026-12-31T00:00:00+03:00"
    assert label.startswith("позавчера")


def test_contract_cost_is_never_an_assistant_card_charge(bot):
    ledger = bot.ledger
    receipt = ledger.add_expense(
        telegram_user_id=2, beneficiary="Автотранспорт", vehicle="Mercedes",
        payment_method="company_contract", amount=Decimal(2000), status="confirmed",
    )
    summary = ledger.assistant_summary(2, "2000-01-01", "2100-01-01")
    assert summary["spent"] == summary["balance"] == summary["count"] == 0
    for limit in [0, 1, 500]:
        context = ledger.finance_question_context(limit=limit)
        assert context[0]["company_contract_total"] == "2000"
        assert context[0]["receipt_amounts_by_sender"] == []
    with pytest.raises(ValueError):
        ledger.add_refund(telegram_user_id=2, expense_id=receipt, amount=Decimal(100))
    assert ledger.update_payment_method(receipt, "personal")
    ledger.add_refund(telegram_user_id=2, expense_id=receipt, amount=Decimal(100))
    assert not ledger.update_payment_method(receipt, "company_contract")
    assert ledger.assistant_balance(2) == -1900


@pytest.mark.parametrize("word, days", [
    ("вчерашние", 1), ("позавчерашние", 2), ("вчерашний", 1), ("позавчерашнего", 2),
])
def test_relative_day_adjectives(word, days):
    from datetime import datetime
    from zoneinfo import ZoneInfo

    now = datetime(2026, 12, 15, 12, tzinfo=ZoneInfo("Europe/Moscow"))
    start, end, _ = TelegramBot.question_period_bounds(f"Покажи {word} траты", now=now)
    assert start.day == 15 - days and end.day == 16 - days


def test_advance_is_gross_subset_on_payment_day_only(bot):
    ledger = bot.ledger
    def add(note, uid=2, status="confirmed", payment=None):
        return ledger.add_expense(
            telegram_user_id=uid, beneficiary="Офис", amount=Decimal("100"),
            status=status, note=note, payment_method=payment,
            created_at="2026-12-31T12:00:00+03:00",
        )

    note = "Аванс 01.01.2027–02.01.2027 уборка"
    receipt = add(note)
    add(note, uid=9)
    add(note, status="rejected")
    add(note, payment="company_contract")
    add("Возврат аванса за другой день")
    ledger.add_refund(telegram_user_id=2, expense_id=receipt, amount=Decimal("20"))
    period = ("2026-12-31", "2027-01-01")
    report = ledger.assistant_summary(2, *period)
    assert report["advances"] == 100
    assert report["spent"] == 200
    assert ledger.assistant_balance(2) == -180
    covered = ledger.assistant_summary(2, "2027-01-01", "2027-01-03")
    assert covered["spent"] == covered["advances"] == 0


@pytest.mark.parametrize("value,expected", [
    ("37310.86", "🟢 +37 310,86 ₽"),
    ("-37310.86", "🔴 −37 310,86 ₽"),
    ("0", "⚪ 0,00 ₽"),
])
def test_balance_sign_in_owner_report_and_assistant_menu(bot, value, expected):
    bot.ledger.add_cash_movement(telegram_user_id=2, kind="opening_balance",
                                 amount=Decimal(value), created_at="2020-01-01")
    send(bot, 1, "💰 Мой остаток")
    assert bot.send_message.await_args.args[1] == f"Текущий остаток: {expected}"
    asyncio.run(bot.send_owner_assistant_report(1, 2))
    assert bot.send_message.await_args.args[1].count(expected) == 3


def test_transfer_display_keeps_decimal_comma_for_both_recipients(bot):
    send(bot, 1, "💳 Получила перевод")
    send(bot, 2, "1234,56")
    for call in bot.send_message.await_args_list[-2:]:
        assert "🟢 +1 234,56 ₽" in call.args[1]


def test_ai_balance_references_and_previous_reply():
    from family_finance.openai_receipts import _balance_fields, _render_balances

    row = dict(record_type="assistant_balance", current="37310.86", opening=None, closing=None)
    fields = _balance_fields([row])
    original = "Текущий остаток у Кристины — 37 310,86 руб."
    assert _render_balances(original, fields) == "Текущий остаток: 🟢 +37 310,86 ₽"
    assert "current_display" not in row
    context = [row, dict(row, current="-100", opening="0", closing="-5.50")]
    fields = _balance_fields(context)
    text = "Остаток — [[BAL0:current]] ₽, [[BAL1:current]]\n[[BAL1:opening]] и [[BAL1:closing]]"
    assert _render_balances(text, fields) == (
        "Остаток: 🟢 +37 310,86 ₽, 🔴 −100,00 ₽\n⚪ 0,00 ₽ и 🔴 −5,50 ₽"
    )
    unrelated = "После перевода баланс вырос на 100 ₽."
    assert _render_balances(unrelated, fields) == unrelated
    assert "не определён" in _render_balances("[[BAL5:current]]", fields)
    assert _balance_fields([{"record_type": "expense"}, row]) == {"[[BAL0:current]]": Decimal("37310.86")}
    for suffix in (" рублей", " рубля", " руб.", " рубль", "\u202f₽"):
        assert _render_balances("[[BAL1:current]]" + suffix, fields) == "🔴 −100,00 ₽"
    assert _render_balances("- [[BAL1:opening]] – [[BAL1:closing]]", fields) == (
        "- ⚪ 0,00 ₽ – 🔴 −5,50 ₽"
    )


def owner_query(bot, text, reply=None):
    message = {"message_id": 88, "chat": {"id": 1}, "from": {"id": 1}, "text": text}
    if reply:
        message["reply_to_message"] = {"caption": reply}
    bot.send_message.reset_mock()
    asyncio.run(bot.handle_update({"message": message}))
    return bot.send_message.await_args_list[0].args[1]


def test_owner_finds_rejected_reply_and_photo_without_changing_totals(bot, tmp_path):
    from dataclasses import replace

    bot.settings = replace(bot.settings, openai_api_key="test")
    path = tmp_path / "receipt.jpg"
    path.touch()
    bot.send_local_photo = AsyncMock()
    with bot.ledger.connect() as db:
        db.execute("INSERT INTO sqlite_sequence(name,seq) VALUES ('expenses',135)")
    reason = "нужен документ целиком, от шапки до нижнего края"
    assert bot.ledger.add_expense(
        telegram_user_id=2, beneficiary="Автотранспорт", amount=Decimal("1200"),
        merchant="Магазин", status="rejected", rejection_reason=reason, receipt_path=str(path),
    ) == 136
    for result in (
        owner_query(bot, "Я про этот чек", "❌ Не принято. Новый чек №136."),
        owner_query(bot, "Почему чек №136 не принят?"),
        owner_query(bot, "№136"),
    ):
        assert "№136" in result and reason in result and "1 200" in result
    owner_query(bot, "Покажи чек №136")
    assert reason in bot.send_local_photo.await_args.args[2]
    assert "не найден" in owner_query(bot, "Чек №137")
    assert bot.ledger.report(start_iso="2000-01-01", end_iso="2100-01-01")[1:] == (0, 0)
    assert not any(row["record_type"] == "expense" for row in bot.ledger.finance_question_context())


def test_owner_receipt_pages_and_status_without_ai(bot):
    for status, label in [
        ("confirmed", "принят"), ("pending", "ждёт уточнения"),
        ("awaiting_ocr", "ждёт распознавания"), ("rejected", "причина не сохранена"),
    ]:
        rid = bot.ledger.add_expense(telegram_user_id=2, beneficiary="Офис", status=status)
        assert label in owner_query(bot, f"Чек №{rid}")
    assert all(f"№{n}" in owner_query(bot, "Все чеки") for n in range(1, 5))
    for _ in range(10):
        expense(bot.ledger)
    rejected = owner_query(bot, "Покажи отклонённые чеки")
    assert "№4" in rejected and "№1" not in rejected
    first = owner_query(bot, "Найди все чеки")
    assert "№14" in first and "№4" not in first
    data = bot.send_message.await_args.args[2]["inline_keyboard"][-1][0]["callback_data"]
    asyncio.run(bot.handle_callback({"id": "test", "from": {"id": 1}, "data": data,
                                     "message": {"chat": {"id": 1}}}))
    second = bot.send_message.await_args.args[1]
    assert "№4" in second and "№5" not in second
