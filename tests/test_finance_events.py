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
