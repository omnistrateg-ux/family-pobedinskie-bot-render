import asyncio
import json
from datetime import datetime
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock

import pytest

from family_finance.config import Settings
from family_finance.database import Ledger
from family_finance.local_receipts import parse_receipt_lines
from family_finance.openai_receipts import recognize_receipt
from family_finance.reconciliation import MOSCOW, reconcile
from family_finance.telegram_api import TelegramBot


@pytest.fixture
def bot(tmp_path):
    path = tmp_path / "test.sqlite3"
    ledger = Ledger(path)
    ledger.upsert_user(telegram_user_id=2, role="assistant", display_name="Test", beneficiary=None)
    obj = TelegramBot(Settings("test", 1, None, "test", path, tmp_path), ledger)
    obj.send_message = AsyncMock()
    yield obj
    asyncio.run(obj.close())


def run(bot, day=2, minute=5):
    asyncio.run(reconcile(bot, datetime(2026, 6, day, 0, minute, tzinfo=MOSCOW)))


def add(bot, group="x", **kw):
    return bot.ledger.add_expense(
        telegram_user_id=2, beneficiary="Офис", amount=Decimal("3.45"),
        receipt_group=group, created_at="2026-06-01T20:59:59+00:00", **kw
    )


def test_closed_day_no_noise_and_late_change(bot):
    add(bot, status="confirmed")
    add(bot, status="rejected")
    add(bot, "contract", status="confirmed", payment_method="company_contract")
    for kind in ("accounting", "transfer", "refund_card"):
        bot.ledger.add_cash_movement(telegram_user_id=2, kind=kind, amount=Decimal(2),
                                     created_at="2026-06-01T00:00:00+03:00")
    run(bot)
    bot.send_message.assert_not_called()
    assert json.loads(bot.ledger.get_setting("assistant_reconciliation:2"))["closing"] == 255
    add(bot, "late", status="confirmed")
    run(bot, 3)
    bot.send_message.assert_awaited_once()
    assert "🟢 +2,55 ₽" in bot.send_message.await_args.args[1]
    assert "🔴 −0,90 ₽" in bot.send_message.await_args.args[1]


def test_snapshot_midnight_alert_once_after_restart(bot):
    bot.ledger.add_cash_movement(telegram_user_id=2, kind="opening_balance",
                                 amount=Decimal(50), created_at="2026-06-01T00:00:00+03:00")
    run(bot, minute=4)
    bot.send_message.assert_not_called()
    run(bot)
    bot.ledger = Ledger(bot.ledger.path)
    run(bot)
    bot.send_message.assert_awaited_once()
    owner, text = bot.send_message.await_args.args
    assert owner == 1 and "🟢 +50,00 ₽" in text and "01.06.2026" in text


def test_repeated_group_concurrent_and_retry(bot, monkeypatch):
    add(bot, status="confirmed")
    add(bot, status="confirmed")
    bot.send_message.side_effect = RuntimeError("offline")
    run(bot)
    bot.send_message.side_effect = None
    run(bot)
    assert bot.send_message.await_count == 1
    monkeypatch.setattr("family_finance.reconciliation.time.time", lambda: 10**10)

    async def both():
        now = datetime(2026, 6, 3, 10, tzinfo=MOSCOW)
        await asyncio.gather(reconcile(bot, now), reconcile(bot, now))

    asyncio.run(both())
    assert bot.send_message.await_count == 2
    assert "Повторный" in bot.send_message.await_args.args[1]
    assert bot.ledger.assistant_balance(2) == Decimal("-6.90")


def test_local_bank_total_with_commission():
    lines = ["Сумма перевода 100 ₽", "Комиссия 0,50 ₽", "Итого 100,50 ₽"]
    assert parse_receipt_lines(lines).amount == Decimal("100.50")
    assert parse_receipt_lines(lines[:2]).amount == 100
    assert parse_receipt_lines(lines + ["Итого по работам 400"]).amount == Decimal("100.50")


@pytest.mark.parametrize("total,expected", [
    ("100.50", "100.50"), (None, "100"), (0, "100"), ("abc", "100"),
    ("", "100"), ("NaN", "100"), ("-1", "100"), ("100.005", "100"),
])
def test_bank_total_read_once(tmp_path, monkeypatch, total, expected):
    photo = tmp_path / "example.jpg"
    photo.write_bytes(b"test")
    client = MagicMock()
    response = MagicMock()
    response.json.return_value = {"output_text": json.dumps({"amount": 100, "bank_total": total})}
    client.__aenter__.return_value.post = AsyncMock(return_value=response)
    monkeypatch.setattr("family_finance.openai_receipts.httpx.AsyncClient", lambda **kw: client)
    result = asyncio.run(recognize_receipt(photo, api_key="test", model="test"))
    assert result.amount == Decimal(expected)
