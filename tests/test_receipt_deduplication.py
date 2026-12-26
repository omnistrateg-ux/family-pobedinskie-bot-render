import asyncio
import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from threading import Barrier
from unittest.mock import AsyncMock

import httpx
import pytest

from family_finance import database
from family_finance.config import Settings
from family_finance.database import Ledger
from family_finance.openai_receipts import ReceiptData, ReceiptItem
from family_finance.telegram_api import TelegramBot


AMOUNT = Decimal("125.50")
ITEM = ReceiptItem("Хлеб", Decimal("1"), AMOUNT, AMOUNT)
DUPLICATE = "Этот чек уже зарегистрирован."
PERIOD = {"start_iso": "2000-01-01", "end_iso": "2100-01-01"}


def photo_message(sender, message_id, file_id, unique_id, *, chat_id=None, caption="Вика"):
    return {
        "message_id": message_id,
        "from": {"id": sender},
        "chat": {"id": sender if chat_id is None else chat_id},
        "caption": caption,
        "photo": [{"file_id": file_id, "file_unique_id": unique_id}],
    }


@pytest.fixture
def photo_bot(tmp_path):
    bots = []

    def create(files, ledger=None):
        settings = Settings(
            telegram_bot_token="unused-test-token",
            admin_telegram_id=1,
            openai_api_key=None,
            openai_model="unused-test-model",
            database_path=tmp_path / "ledger.sqlite3",
            receipts_dir=tmp_path / "receipts",
        )
        bot = TelegramBot(settings, ledger or Ledger(settings.database_path))
        bots.append(bot)

        async def telegram_file(method, *, file_id):
            assert method == "getFile"
            return {"file_path": f"photos/{file_id}.jpg"}

        async def download(url):
            name = Path(url).stem
            return httpx.Response(200, content=files[name], request=httpx.Request("GET", url))

        bot.api = AsyncMock(side_effect=telegram_file)
        bot.client.get = AsyncMock(side_effect=download)
        bot.send_message = AsyncMock()
        bot.send_photo = AsyncMock()
        bot._recognize_photo_receipt = AsyncMock(
            return_value=(ReceiptData(True, AMOUNT, "Магазин", "питание", (ITEM,), True, "2026-12-25"), "")
        )
        return bot

    yield create
    for bot in bots:
        asyncio.run(bot.close())


def register(ledger, **overrides):
    fields = {
        "chat_id": 11,
        "message_id": 52,
        "telegram_user_id": 11,
        "file_unique_id": "telegram-photo",
        "photo_sha256": sha256(b"photo").hexdigest(),
        "beneficiary": "Вика",
        "amount": AMOUNT,
        "merchant": "Магазин",
        "category": "питание",
        "vehicle": None,
        "payment_method": None,
        "note": None,
        "receipt_path": str(ledger.path.with_suffix(".jpg")),
        "rejection_reason": None,
        "status": "confirmed",
        "items": (ITEM,),
        "pending_settings": {},
    }
    return ledger.add_photo_receipt(**(fields | overrides))


def row_counts(ledger):
    with ledger.connect() as connection:
        return tuple(
            connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            for table in ("expenses", "receipt_items", "receipt_photo_keys")
        )


def test_replayed_telegram_message_is_rejected_after_restart(photo_bot):
    first = photo_bot({"first": b"original photo"})
    first.ledger.upsert_user(
        telegram_user_id=11, role="driver", display_name="Водитель", beneficiary=None
    )
    asyncio.run(first.handle_update({"update_id": 1, "message": photo_message(11, 52, "first", "id-1")}))

    restarted = photo_bot({})
    ledger = restarted.ledger
    ledger.set_setting("pending_beneficiary:11", "Марик")
    asyncio.run(restarted.handle_update({
        "update_id": 2,
        "message": photo_message(11, 52, "redelivery", "different-file-id"),
    }))

    restarted.send_message.assert_awaited_once_with(11, DUPLICATE)
    restarted.api.assert_not_awaited()
    restarted.send_photo.assert_not_awaited()
    assert ledger.get_setting("pending_beneficiary:11") == "Марик"
    assert row_counts(ledger) == (1, 1, 1)
    original = ledger.get_expense(1)
    assert Path(original.receipt_path).read_bytes() == b"original photo"
    assert ledger.receipt_items(1)[0].total == AMOUNT


def test_registry_persists_in_a_fresh_python_process(tmp_path):
    ledger = Ledger(tmp_path / "ledger.sqlite3")
    assert register(ledger).expense_id == 1
    script = """
import sys
from pathlib import Path
from family_finance.database import Ledger

ledger = Ledger(Path(sys.argv[1]))
assert ledger.has_photo_receipt(
    chat_id=11, message_id=52, telegram_user_id=11, file_unique_id=None
)
assert ledger.has_photo_receipt(
    chat_id=22, message_id=53, telegram_user_id=22, file_unique_id="telegram-photo"
)
assert ledger.has_photo_receipt(
    chat_id=33, message_id=54, telegram_user_id=33, file_unique_id=None, photo_sha256=sys.argv[2]
)
"""
    subprocess.run(
        [sys.executable, "-B", "-c", script, str(ledger.path), sha256(b"photo").hexdigest()],
        cwd=Path(__file__).resolve().parents[1],
        check=True,
        capture_output=True,
        timeout=10,
    )


@pytest.mark.parametrize("match_key", ["file_unique_id", "sha256"])
def test_photo_duplicate_across_senders_and_categories(photo_bot, match_key):
    bot = photo_bot({"first": b"receipt", "second": b"receipt"})
    ledger = bot.ledger
    asyncio.run(bot.handle_photo(photo_message(11, 52, "first", "telegram-id")))
    pending = {
        "pending_beneficiary:22": "Автотранспорт",
        "pending_children:22": "Егор|Марик",
        "pending_vehicle:22": "Mercedes",
        "pending_payment_method:22": "company_contract",
    }
    for key, value in pending.items():
        ledger.set_setting(key, value)
    unique_id = "telegram-id" if match_key == "file_unique_id" else "new-id"
    asyncio.run(bot.handle_photo(photo_message(22, 53, "second", unique_id, caption="")))

    assert bot.send_message.await_args.args == (22, DUPLICATE)
    assert bot.api.await_count == (1 if match_key == "file_unique_id" else 2)
    assert bot.client.get.await_count == bot.api.await_count
    assert bot._recognize_photo_receipt.await_count == 1
    assert bot.send_photo.await_count == 1
    assert {key: ledger.get_setting(key) for key in pending} == pending
    assert row_counts(ledger) == (1, 1, 1)
    assert len(list(bot.settings.receipts_dir.iterdir())) == 1


def test_distinct_photos_with_same_message_id_in_different_chats_warn_and_are_counted(photo_bot):
    bot = photo_bot({"first": b"photo from group", "second": b"photo from private chat"})
    asyncio.run(bot.handle_photo(photo_message(11, 50, "first", "group-id", chat_id=-200,
                                               caption="Вика и Егор")))
    asyncio.run(bot.handle_photo(photo_message(11, 50, "second", "private-id", caption="Марик")))

    assert row_counts(bot.ledger) == (2, 2, 2)
    assert "За сутки уже встречались" in bot.send_message.await_args.args[1]
    assert "За сутки уже встречались" in bot.send_photo.await_args.args[2]
    expenses, total, count = bot.ledger.report(**PERIOD)
    assert total == AMOUNT * 2
    assert count == 2
    by_beneficiary = {expense.beneficiary: Path(expense.receipt_path) for expense in expenses}
    assert by_beneficiary["Вика + Егор"].read_bytes() == b"photo from group"
    assert by_beneficiary["Марик"].read_bytes() == b"photo from private chat"


def test_parallel_handlers_keep_losing_senders_selection_and_only_one_photo(photo_bot):
    bot = photo_bot({"first": b"same photo", "second": b"same photo"})
    ledger = bot.ledger
    ledger.set_setting("pending_beneficiary:11", "Вика")
    ledger.set_setting("pending_beneficiary:22", "Егор")

    async def deliver_concurrently():
        ready = asyncio.Barrier(2)

        async def recognize(path, *, allow_bank=False):
            await ready.wait()
            return ReceiptData(True, AMOUNT, "Магазин", "питание", (ITEM,), True, "2026-12-25"), ""

        bot._recognize_photo_receipt.side_effect = recognize
        await asyncio.gather(
            bot.handle_photo(photo_message(11, 1, "first", "first-id", caption="")),
            bot.handle_photo(photo_message(22, 2, "second", "second-id", caption="")),
        )

    asyncio.run(asyncio.wait_for(deliver_concurrently(), timeout=5))

    assert row_counts(ledger) == (1, 1, 1)
    assert bot._recognize_photo_receipt.await_count == 2
    assert bot.send_photo.await_count == 1
    winner = ledger.get_expense(1).telegram_user_id
    loser = 22 if winner == 11 else 11
    assert ledger.get_setting(f"pending_beneficiary:{winner}") is None
    assert ledger.get_setting(f"pending_beneficiary:{loser}") == {11: "Вика", 22: "Егор"}[loser]
    bot.send_message.assert_any_await(loser, DUPLICATE)
    assert len(list(bot.settings.receipts_dir.iterdir())) == 1


@pytest.mark.parametrize("match_key", ["message", "file_unique_id", "sha256"])
def test_simultaneous_sqlite_writers_share_uniqueness(tmp_path, match_key):
    ledger = Ledger(tmp_path / "ledger.sqlite3")
    other_ledger = Ledger(ledger.path)
    other = {
        "chat_id": 22,
        "telegram_user_id": 22,
        "message_id": 99,
        "file_unique_id": "other-id",
        "photo_sha256": sha256(b"other photo").hexdigest(),
    }
    if match_key == "message":
        other.update(chat_id=11, message_id=52)
    elif match_key == "file_unique_id":
        other["file_unique_id"] = "telegram-photo"
    else:
        other["photo_sha256"] = sha256(b"photo").hexdigest()

    ready = Barrier(2, timeout=5)

    def submit(to_ledger, fields):
        ready.wait()
        return register(to_ledger, **fields)

    with ThreadPoolExecutor(max_workers=2) as executor:
        first = executor.submit(submit, ledger, {})
        second = executor.submit(submit, other_ledger, other)
        results = [first.result(timeout=10), second.result(timeout=10)]

    assert sum(result.expense_id is not None for result in results) == 1
    assert row_counts(Ledger(ledger.path)) == (1, 1, 1)


@pytest.mark.parametrize(("chat_id", "message_id", "file_id", "digest"), [
    (11, 52, "distinct-id", sha256(b"distinct").hexdigest()),
    (22, 53, "telegram-photo", sha256(b"distinct").hexdigest()),
    (22, 53, "distinct-id", sha256(b"photo").hexdigest()),
])
def test_sqlite_registry_enforces_each_key(tmp_path, chat_id, message_id, file_id, digest):
    ledger = Ledger(tmp_path / "ledger.sqlite3")
    assert register(ledger).expense_id == 1
    other_expense_id = ledger.add_expense(telegram_user_id=22, beneficiary="Егор")
    with pytest.raises(sqlite3.IntegrityError, match="UNIQUE constraint failed"):
        with ledger.connect() as connection:
            connection.execute(
                """
                INSERT INTO receipt_photo_keys(
                    expense_id, chat_id, message_id, file_unique_id, photo_sha256
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (other_expense_id, chat_id, message_id, file_id, digest),
            )
    assert row_counts(ledger) == (2, 1, 1)


@pytest.mark.parametrize("stage", [
    "INSERT ON receipt_photo_keys",
    "INSERT ON receipt_items WHEN NEW.name = 'Second item'",
    "DELETE ON settings",
])
def test_failure_rolls_back_expense_items_keys_and_selection(tmp_path, stage):
    ledger = Ledger(tmp_path / "ledger.sqlite3")
    pending = {"pending_beneficiary:11": "Вика"}
    ledger.set_setting("pending_beneficiary:11", "Вика")
    with ledger.connect() as connection:
        connection.execute(
            f"CREATE TRIGGER reject_receipt BEFORE {stage} "
            "BEGIN SELECT RAISE(ABORT, 'injected test failure'); END"
        )
    second_item = ReceiptItem("Second item", Decimal("1"), AMOUNT, AMOUNT)
    with pytest.raises(sqlite3.IntegrityError, match="injected test failure"):
        register(ledger, items=(ITEM, second_item), pending_settings=pending)
    restored = Ledger(ledger.path)
    assert row_counts(restored) == (0, 0, 0)
    assert restored.get_setting("pending_beneficiary:11") == "Вика"
    with restored.connect() as connection:
        connection.execute("DROP TRIGGER reject_receipt")

    retry = register(restored, items=(ITEM, second_item), pending_settings=pending)
    assert retry.expense_id is not None
    assert row_counts(restored) == (1, 2, 1)
    assert restored.get_setting("pending_beneficiary:11") is None


def test_failed_registration_cleans_only_its_staged_photo(photo_bot):
    bot = photo_bot({"first": b"old photo", "second": b"new photo"})
    asyncio.run(bot.handle_photo(photo_message(11, 52, "first", "old-id")))
    ledger = bot.ledger
    original = Path(ledger.get_expense(1).receipt_path)
    with ledger.connect() as connection:
        connection.execute(
            "CREATE TRIGGER reject_receipt BEFORE INSERT ON receipt_items "
            "BEGIN SELECT RAISE(ABORT, 'cannot save item'); END"
        )
    with pytest.raises(sqlite3.IntegrityError, match="cannot save item"):
        asyncio.run(bot.handle_photo(photo_message(22, 53, "second", "new-id")))
    assert row_counts(ledger) == (1, 1, 1)
    assert list(bot.settings.receipts_dir.iterdir()) == [original]
    assert original.read_bytes() == b"old photo"


def test_failed_telegram_reply_does_not_remove_committed_receipt(photo_bot):
    bot = photo_bot({"first": b"photo"})
    message = photo_message(11, 52, "first", "telegram-id")
    bot.send_message.side_effect = RuntimeError("reply failed")
    with pytest.raises(RuntimeError, match="reply failed"):
        asyncio.run(bot.handle_photo(message))

    restarted = photo_bot({})
    asyncio.run(restarted.handle_photo(message))
    restarted.send_message.assert_awaited_once_with(11, DUPLICATE)
    assert row_counts(restarted.ledger) == (1, 1, 1)
    assert Path(restarted.ledger.get_expense(1).receipt_path).read_bytes() == b"photo"


def test_legacy_duplicates_and_missing_photos_are_safe_to_migrate(tmp_path):
    ledger = Ledger(tmp_path / "ledger.sqlite3")
    for name in ("first.jpg", "second.jpg"):
        (tmp_path / name).write_bytes(b"identical historical photo")
        ledger.add_expense(
            telegram_user_id=11, beneficiary="Вика", amount=AMOUNT,
            receipt_group="11:52", receipt_path=str(tmp_path / name), status="confirmed",
        )
    ledger.add_expense(
        telegram_user_id=11, beneficiary="Вика", amount=AMOUNT,
        receipt_group="11:53", receipt_path=str(tmp_path / "missing.jpg"), status="confirmed",
    )
    with ledger.connect() as connection:
        connection.execute("DROP TABLE receipt_photo_keys")
        connection.execute("DELETE FROM settings WHERE key = 'receipt_photo_hash_backfill_v1'")

    migrated = Ledger(ledger.path)
    assert row_counts(migrated) == (3, 0, 1)
    assert migrated.has_photo_receipt(
        chat_id=11, message_id=53, telegram_user_id=11, file_unique_id=None
    )
    assert not migrated.has_photo_receipt(
        chat_id=-200, message_id=53, telegram_user_id=11, file_unique_id=None
    )
    duplicate = register(
        migrated, chat_id=22, telegram_user_id=22,
        photo_sha256=sha256(b"identical historical photo").hexdigest(),
    )
    assert duplicate.expense_id is None
    assert row_counts(Ledger(ledger.path)) == (3, 0, 1)
    assert migrated.report(**PERIOD)[1:] == (AMOUNT * 3, 2)
    assert (tmp_path / "first.jpg").read_bytes() == (tmp_path / "second.jpg").read_bytes()


def test_migration_from_schema_without_receipt_group(tmp_path):
    db_path = tmp_path / "ledger.sqlite3"
    photo_path = tmp_path / "old.jpg"
    photo_path.write_bytes(b"old schema photo")
    with sqlite3.connect(db_path) as connection:
        connection.execute(
            """
            CREATE TABLE expenses (
                id INTEGER PRIMARY KEY,
                created_at TEXT NOT NULL,
                telegram_user_id INTEGER NOT NULL,
                beneficiary TEXT NOT NULL,
                amount_kopecks INTEGER,
                merchant TEXT,
                category TEXT,
                receipt_path TEXT,
                status TEXT NOT NULL
            )
            """
        )
        connection.execute(
            """
            INSERT INTO expenses VALUES
                (1, '2026-01-01', 11, 'Вика', 12550, 'Магазин', 'питание', ?, 'confirmed')
            """,
            (str(photo_path),),
        )

    ledger = Ledger(db_path)
    assert row_counts(ledger) == (1, 0, 1)
    assert ledger.get_expense(1).receipt_group == "legacy-1"
    assert ledger.report(**PERIOD)[1:] == (AMOUNT, 1)
    assert register(
        ledger, photo_sha256=sha256(b"old schema photo").hexdigest()
    ).expense_id is None


@pytest.mark.parametrize(("age", "amount", "merchant", "warns"), [
    (timedelta(hours=24), AMOUNT, "  МАГАЗИН\u00a0", True),
    (timedelta(hours=24, seconds=1), AMOUNT, "Магазин", False),
    (timedelta(seconds=-1), AMOUNT, "Магазин", False),
    (timedelta(minutes=1), AMOUNT + Decimal("0.01"), "Магазин", False),
    (timedelta(minutes=1), AMOUNT, "Другой продавец", False),
    (timedelta(minutes=1), AMOUNT, "  ", False),
    (timedelta(minutes=1), None, "Магазин", False),
])
def test_probable_duplicate_window_and_false_matches(tmp_path, monkeypatch, age, amount, merchant, warns):
    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 14, 12, tzinfo=timezone.utc)

    monkeypatch.setattr(database, "datetime", FrozenDateTime)
    ledger = Ledger(tmp_path / "ledger.sqlite3")
    other_zone = timezone(timedelta(hours=3))
    old_date = (FrozenDateTime.now() - age).astimezone(other_zone)
    ledger.add_expense(
        telegram_user_id=22, beneficiary="Егор", amount=amount, merchant=merchant,
        status="confirmed", created_at=old_date.isoformat(),
    )
    receipt = register(ledger)
    assert receipt.expense_id is not None
    assert receipt.possible_duplicate is warns
    assert row_counts(ledger) == (2, 1, 1)


def test_photo_deduplication_preserves_assistant_and_vehicle_accounting(photo_bot):
    bot = photo_bot({"assistant": b"office lunch", "vehicle": b"repair bill"})
    ledger = bot.ledger
    ledger.upsert_user(
        telegram_user_id=11, role="assistant", display_name="Помощник", beneficiary=None
    )
    ledger.set_setting("pending_beneficiary:11", "Офис")
    ledger.add_cash_movement(telegram_user_id=11, kind="transfer", amount=Decimal("1000"))
    asyncio.run(bot.handle_photo(photo_message(11, 52, "assistant", "assistant-id", caption="Обед")))
    asyncio.run(bot.handle_photo(photo_message(22, 53, "vehicle", "vehicle-id",
                                              caption="Мойка Mercedes, безнал")))
    ledger.set_setting("pending_beneficiary:11", "Обучение")
    asyncio.run(bot.handle_photo(photo_message(11, 54, "vehicle", "vehicle-id", caption="Поездка")))
    asyncio.run(bot.handle_photo(photo_message(22, 55, "assistant", "assistant-id", caption="Егор")))

    assert row_counts(ledger) == (2, 2, 2)
    assert ledger.get_setting("pending_beneficiary:11") == "Обучение"
    assert ledger.assistant_balance(11) == Decimal("1000") - AMOUNT
    personal, personal_total, count = ledger.report(**PERIOD)
    assert (personal_total, count) == (AMOUNT, 1)
    assert [expense.beneficiary for expense in personal] == ["Офис"]
    company, company_total = ledger.company_contract_report(**PERIOD)
    assert company_total == AMOUNT
    assert [(expense.beneficiary, expense.vehicle) for expense in company] == [
        ("Автотранспорт", "Mercedes")
    ]


def test_corrected_caption_after_rejection_and_restart(photo_bot):
    bot = photo_bot({"first": b"same", "second": b"same"})
    ledger = bot.ledger
    ledger.upsert_user(telegram_user_id=11, role="assistant", display_name="Test", beneficiary=None)
    ledger.set_setting("pending_beneficiary:11", "Офис")
    first = photo_message(11, 1, "first", "id", caption="")
    asyncio.run(bot.handle_photo(first))
    assert ledger.get_expense(1).status == "rejected"
    assert ledger.get_setting("pending_beneficiary:11") == "Офис"
    original = Path(ledger.get_expense(1).receipt_path)
    bot.ledger = Ledger(ledger.path)
    asyncio.run(bot.handle_photo(first))
    assert bot.send_message.await_args.args == (11, DUPLICATE)
    asyncio.run(bot.handle_photo(photo_message(11, 2, "second", "id", caption="Обед")))
    assert "За сутки уже встречались" not in bot.send_message.await_args.args[1]
    assert ledger.get_expense(2).beneficiary == "Офис"
    assert ledger.get_setting("pending_beneficiary:11") is None
    asyncio.run(bot.handle_photo(photo_message(22, 3, "second", "new-id")))
    assert bot.send_message.await_args.args == (22, DUPLICATE)
    assert ledger.report(**PERIOD)[1:] == (AMOUNT, 1)
    assert ledger.assistant_balance(11) == -AMOUNT
    assert original.read_bytes() == b"same"


@pytest.mark.parametrize("old_status", ["rejected", "pending"])
def test_rejected_legacy_keys_preserve_message_only(tmp_path, old_status):
    ledger = Ledger(tmp_path / "test.db")
    register(ledger)
    with ledger.connect() as conn:
        conn.execute(
            "UPDATE expenses SET status=?, rejection_reason='нет подписи'", (old_status,)
        )
        conn.execute("DROP TABLE rejected_photo_messages")
    for _ in range(2):
        ledger = Ledger(ledger.path)
        assert register(ledger).expense_id is None
    assert register(ledger, message_id=53).expense_id == 2
    assert ledger.report(**PERIOD)[1:] == (AMOUNT, 1)


def test_explicit_rejection_cannot_be_confirmed_via_old_buttons(tmp_path):
    ledger = Ledger(tmp_path / "test.db")
    receipt = ledger.add_expense(
        telegram_user_id=11, beneficiary="Не распределено", amount=AMOUNT,
        status="rejected", rejection_reason="нет подписи",
    )
    assert ledger.recover_unallocated_receipts() == []
    assert not ledger.update_beneficiary(receipt, "Вика")
    assert not ledger.update_vehicle(receipt, "Tank")
    assert not ledger.update_payment_method(receipt, "personal")
    assert ledger.get_expense(receipt).status == "rejected"
    assert ledger.report(**PERIOD)[1:] == (0, 0)


def test_contract_reassignment_and_stale_buttons(tmp_path):
    ledger = Ledger(tmp_path / "test.db")
    receipt = register(
        ledger, beneficiary="Автотранспорт", vehicle="Mercedes", payment_method="company_contract"
    ).expense_id
    assert ledger.company_contract_report(**PERIOD)[1] == AMOUNT
    assert ledger.update_vehicle(receipt, "Tank")
    assert not ledger.update_payment_method(receipt, "company_contract")
    assert ledger.get_expense(receipt).payment_method == "personal"
    assert ledger.company_contract_report(**PERIOD)[1] == 0
    assert ledger.report(**PERIOD)[1:] == (AMOUNT, 1)
    assert ledger.update_vehicle(receipt, "Mercedes")
    assert ledger.get_expense(receipt).status == "pending"
    assert ledger.update_payment_method(receipt, "company_contract")
    assert ledger.update_beneficiary(receipt, "Вика")
    assert not ledger.update_vehicle(receipt, "Tank")
    assert ledger.get_expense(receipt).vehicle is None
    assert ledger.report(**PERIOD)[1:] == (AMOUNT, 1)


def test_summary_covers_full_period_beyond_detail_limit(tmp_path):
    ledger = Ledger(tmp_path / "test.db")
    with ledger.connect() as conn:
        conn.executemany(
            """
            INSERT INTO expenses(created_at, telegram_user_id, beneficiary, amount_kopecks,
                                 status, receipt_group)
            VALUES ('2026-01-01', 11, 'Вика', 10000, 'confirmed', ?)
            """,
            [(str(i),) for i in range(501)],
        )
    ledger.add_expense(
        telegram_user_id=11, beneficiary="Автотранспорт", vehicle="Mercedes",
        payment_method="company_contract", amount=AMOUNT, status="confirmed",
        created_at="2026-01-02",
    )
    ledger.add_expense(
        telegram_user_id=11, beneficiary="Егор", amount=AMOUNT, status="confirmed",
        created_at="2025-01-01",
    )
    period = dict(start_iso="2026-01-01", end_iso="2026-02-01")
    for limit in (0, 1, 500, 600):
        context = ledger.finance_question_context(**period, limit=limit)
        assert len(context) == 1 + min(limit, 502)
        assert context[0]["personal_expense_total"] == "50100"
        assert context[0]["personal_expense_count"] == 501
        assert context[0]["company_contract_total"] == str(AMOUNT.normalize())
        assert context[0]["by_beneficiary"] == [{"name": "Вика", "total": "50100", "count": 501}]


def test_vehicle_selection_before_photo_resets_payment(photo_bot):
    bot = photo_bot({"first": b"vehicle"})
    download_api = bot.api
    bot.api = AsyncMock()

    def choose(data):
        asyncio.run(bot.handle_callback({
            "from": {"id": 1}, "message": {"chat": {"id": 1}}, "id": data, "data": data,
        }))

    choose("vehicle:Mercedes")
    choose("payment:company_contract")
    choose("vehicle:Tank")
    choose("payment:company_contract")
    assert bot.ledger.get_setting("pending_vehicle:1") == "Tank"
    choose("vehicle:Mercedes")
    bot.api = download_api
    asyncio.run(bot.handle_photo(photo_message(1, 1, "first", "id", caption="")))
    receipt = bot.ledger.get_expense(1)
    assert receipt.vehicle == "Mercedes"
    assert receipt.status == "pending"
    assert receipt.payment_method is None


def test_movement_summary_across_detail_limit(tmp_path):
    ledger = Ledger(tmp_path / "test.db")
    with ledger.connect() as conn:
        conn.executemany(
            """
            INSERT INTO cash_movements(created_at, telegram_user_id, kind, amount_kopecks)
            VALUES ('2026-01-01', ?, ?, 10000)
            """,
            [(11, "transfer")] * 501 + [(22, "transfer"), (11, "refund_card")],
        )
    context = ledger.finance_question_context(**PERIOD)
    assert len([r for r in context if r["record_type"] == "cash_movement"]) == 500
    assert {
        (r["sender_telegram_id"], r["kind"]): r["total"]
        for r in context if r["record_type"] == "cash_movement_summary"
    } == {(11, "transfer"): "50100", (22, "transfer"): "100", (11, "refund_card"): "100"}


def test_advance_photo_counts_once_and_preserves_service_period(photo_bot):
    bot = photo_bot({"first": b"advance"})
    ledger = bot.ledger
    ledger.upsert_user(telegram_user_id=11, role="assistant", display_name="Test", beneficiary=None)
    ledger.set_setting("pending_beneficiary:11", "Сиделка")
    msg = photo_message(11, 1, "first", "id", caption="аванс 5.12.2026 - 6.12.2026 сиделка")
    asyncio.run(bot.handle_photo(msg))
    assert "05.12.2026–06.12.2026" in bot.send_message.await_args.args[1]
    assert "05.12.2026–06.12.2026" in bot.send_photo.await_args.args[2]
    bot.ledger = Ledger(ledger.path)
    asyncio.run(bot.handle_photo(dict(msg, message_id=2)))
    assert bot.send_message.await_args.args == (11, DUPLICATE)
    assert ledger.get_expense(1).note == "Аванс 05.12.2026–06.12.2026 сиделка"
    assert ledger.assistant_balance(11) == -AMOUNT
    summary = ledger.assistant_summary(11, **PERIOD)
    assert summary["spent"] == summary["advances"] == AMOUNT
    assert summary["count"] == 1
    assert ledger.report(**PERIOD)[1:] == (AMOUNT, 1)


@pytest.mark.parametrize("caption", [
    "Аванс", "Аванс 31.02.2026 уход", "Аванс 10.01.2026–09.01.2026 уход",
    "Аванс 10.01.2026 - уход", "Аванс 10.01.2026–12.01.2026",
])
def test_bad_advance_keeps_category_and_allows_correction(photo_bot, caption):
    bot = photo_bot({"first": b"advance"})
    ledger = bot.ledger
    ledger.upsert_user(telegram_user_id=11, role="assistant", display_name="Test", beneficiary=None)
    ledger.set_setting("pending_beneficiary:11", "Офис")
    msg = photo_message(11, 1, "first", "id", caption=caption)
    asyncio.run(bot.handle_photo(msg))
    assert ledger.get_setting("pending_beneficiary:11") == "Офис"
    assert row_counts(ledger) == (0, 0, 0)
    bot._recognize_photo_receipt.assert_not_awaited()
    asyncio.run(bot.handle_photo(dict(msg, message_id=2, caption="Аванс 10.01.2026 уборка")))
    assert ledger.get_expense(1).beneficiary == "Офис"
    assert ledger.assistant_balance(11) == -AMOUNT


def test_rejected_advance_does_not_confirm_a_payment(photo_bot):
    bot = photo_bot({"first": b"advance"})
    bot.ledger.upsert_user(telegram_user_id=11, role="assistant", display_name="Test", beneficiary=None)
    msg = photo_message(11, 1, "first", "id", caption="Аванс 05.12.2026 уборка")
    asyncio.run(bot.handle_photo(msg))
    assert bot.ledger.get_expense(1).status == "rejected"
    assert "Аванс за" not in bot.send_message.await_args.args[1]
    assert "Аванс за" not in bot.send_photo.await_args.args[2]
    assert bot.ledger.assistant_summary(11, **PERIOD)["advances"] == 0


def test_transponders_and_exact_replay(tmp_path):
    ledger = Ledger(tmp_path / "ledger.sqlite3")
    register(ledger, note="Транспондер Денис")
    second = register(ledger, message_id=53, photo_sha256="b"*64,
                      file_unique_id="next", note="Транспондер Андрей")
    assert second.expense_id and not second.possible_duplicate
    assert register(ledger, note="Транспондер Андрей").expense_id is None
    same = register(ledger, message_id=54, photo_sha256="c"*64,
                    file_unique_id="third", note="Транспондер Андрей")
    assert same.possible_duplicate


@pytest.mark.parametrize("full,items", [
    (False, (ITEM,)), (True, ()), (True, (ReceiptItem("Оплата", None, None, AMOUNT),)),
    (True, (ReceiptItem("Хлеб", None, None, Decimal("10")),)),
])
def test_bad_documents_never_spend(photo_bot, full, items):
    bot = photo_bot({"doc": b"receipt"})
    bot._recognize_photo_receipt.return_value = (
        ReceiptData(True, AMOUNT, "Тест", "дом", items, full, "2026-12-25"), "")
    asyncio.run(bot.handle_photo(photo_message(11, 52, "doc", "id")))
    assert bot.ledger.get_expense(1).status == "rejected"
    assert bot.ledger.report(**PERIOD)[2] == 0


def test_outage_and_missing_sender(photo_bot):
    from family_finance.telegram_api import service_error, LIMIT_TEXT
    response = httpx.Response(429, json={"error": {"code": "api_key_spend_limit_exceeded"}})
    err = httpx.HTTPStatusError("limit", request=httpx.Request("GET", "https://example.org"), response=response)
    assert service_error(err) == LIMIT_TEXT
    bot = photo_bot({"doc": b"receipt"})
    bot.ledger.upsert_user(telegram_user_id=11, role="driver", display_name="………", beneficiary=None)
    bot._recognize_photo_receipt.return_value = (ReceiptData(False,None,None,None,unavailable=LIMIT_TEXT), "")
    asyncio.run(bot.handle_photo(photo_message(11, 52, "doc", "id")))
    assert bot.ledger.get_expense(1).status == "awaiting_ocr"
    assert bot.ledger.report(**PERIOD)[2] == 0
    assert "Отправитель не определён" in bot.send_photo.await_args.args[2]
    assert "Переснимать не нужно" in bot.send_message.await_args.args[1]
    assert register(bot.ledger, message_id=53, photo_sha256=sha256(b"receipt").hexdigest(),
                    file_unique_id="id").expense_id


def test_new_photo_same_fiscal_document_once(tmp_path):
    ledger = Ledger(tmp_path / "ledger.sqlite3")
    data = ReceiptData(True, AMOUNT, "Тест", "дом", (ITEM,), True, "2026-12-25",
                       reference="FN:1234567890123456:123:56789")
    ref = data.reference_digest()
    assert ref and register(ledger, reference_digest=ref).expense_id
    assert register(ledger, reference_digest=ref, message_id=53, photo_sha256="b"*64,
                    file_unique_id="photo2", note="Другая подпись").expense_id is None
    assert ledger.report(**PERIOD)[2] == 1


@pytest.mark.parametrize("role,as_file,accepted", [
    ("assistant", True, True), ("assistant", False, True),
    ("owner", False, True), ("driver", False, False),
])
def test_bank_payment_by_role(photo_bot, monkeypatch, role, as_file, accepted):
    import json
    from dataclasses import replace
    from unittest.mock import MagicMock

    uid = 1 if role == "owner" else 22
    bot = photo_bot({"bank": b"%PDF-1.4" if as_file else b"image"})
    bot.settings = replace(bot.settings, openai_api_key="test")
    del bot._recognize_photo_receipt
    bot.send_receipt_file = AsyncMock()
    if uid != 1:
        bot.ledger.upsert_user(telegram_user_id=uid, role=role, display_name="Test", beneficiary=None)
    bot.ledger.set_setting(f"pending_beneficiary:{uid}", "Семья")
    message = photo_message(uid, 12, "bank", "bank-file", caption="Обед")
    if as_file:
        message["document"] = dict(message.pop("photo")[0], mime_type="application/pdf")
    data = {"is_receipt": True, "kind": "bank", "paid_out": True, "merchant": "Кафе",
            "principal": 600, "commission": 3.00, "bank_total": 603.00,
            "document_date": "2026-01-02", "complete": False, "items": []}
    response = MagicMock()
    response.json.return_value = {"output_text": json.dumps(data)}
    client = MagicMock()
    post = client.__aenter__.return_value.post = AsyncMock(return_value=response)
    monkeypatch.setattr("family_finance.openai_receipts.httpx.AsyncClient", lambda **kw: client)
    asyncio.run(bot.handle_update({"message": message}))
    content = post.await_args.kwargs["json"]["input"][0]["content"]
    assert content[1]["type"] == ("input_file" if as_file else "input_image")
    assert ('kind="bank"' in content[0]["text"]) == accepted
    row = bot.ledger.get_expense(1)
    if not accepted:
        assert row.status == "rejected"
        assert bot.ledger.report(**PERIOD)[1] == 0
        return
    assert row.status == "confirmed" and row.amount == Decimal("603.00")
    assert [i.total for i in bot.ledger.receipt_items(1)] == [Decimal(600), Decimal("3.00")]
    if as_file:
        bot.send_receipt_file.assert_awaited_once()
    asyncio.run(bot.handle_update({"message": dict(message, message_id=13)}))
    assert bot.ledger.report(**PERIOD)[1:] == (Decimal("603.00"), 1)
    if role == "assistant":
        assert bot.ledger.assistant_balance(uid) == Decimal("-603.00")


@pytest.mark.parametrize("changes,expected", [
    ({"bank_total": None}, "603.00"),
    ({"commission": None, "principal": None}, "603.00"),
    ({"bank_total": None, "commission": 0}, "600"),
    ({"bank_total": 600}, None),
    ({"paid_out": False}, None),
    ({"document_date": ""}, None),
    ({"merchant": None}, None),
    ({"commission": -1}, None),
    ({"commission": None, "bank_total": None}, None),
])
def test_bank_amount_validation(changes, expected):
    from family_finance.openai_receipts import _bank_receipt

    receipt = _bank_receipt({"is_receipt": True, "paid_out": True, "merchant": "Кафе",
                             "document_date": "2026-01-02", "principal": 600,
                             "commission": "3.00", "bank_total": "603.00", **changes})
    if expected is None:
        assert receipt.issue()
    else:
        assert not receipt.issue()
        assert receipt.amount == Decimal(expected)


def review_click(bot, data, user=1, chat=1):
    asyncio.run(bot.handle_update({"callback_query": {
        "id": "test", "from": {"id": user}, "data": data,
        "message": {"chat": {"id": chat}, "message_id": 78},
    }}))


def test_review_controls_and_access(photo_bot):
    bot = photo_bot({"demo": b"demo"})
    bot._recognize_photo_receipt.return_value = (
        ReceiptData(True, AMOUNT, "Shop", "other"), "summary"
    )
    asyncio.run(bot.handle_photo(photo_message(11, 5, "demo", "file")))
    rows = bot.send_photo.await_args.args[3]["inline_keyboard"]
    assert [row[0]["callback_data"] for row in rows[:2]] == ["owner:accept:1", "owner:keep:1"]
    assert "owner:accept" not in str(bot.send_message.await_args_list)
    bot.api = AsyncMock()
    review_click(bot, "owner:accept:1", user=11)
    review_click(bot, "owner:accept:1", chat=-123)
    assert bot.ledger.get_expense(1).status == "rejected"
    reason = bot.ledger.get_expense(1).rejection_reason
    review_click(bot, "owner:keep:1")
    assert bot.ledger.get_expense(1).rejection_reason == reason
    assert bot.ledger.report(**PERIOD)[1] == 0
    bot.send_local_photo = AsyncMock()
    asyncio.run(bot.send_owner_receipt(1, 1))
    assert bot.send_message.await_args.args[2]["inline_keyboard"] == rows
    review_click(bot, "owner:accept:1")
    review_click(bot, "owner:accept:1")
    review_click(bot, "owner:keep:1")
    ledger = Ledger(bot.ledger.path)
    assert ledger.get_expense(1).status == "confirmed"
    assert ledger.report(**PERIOD)[1:] == (AMOUNT, 1)
    assert ledger.has_photo_receipt(chat_id=11, message_id=9, telegram_user_id=11,
                                    file_unique_id="file")
    with ledger.connect() as db:
        assert tuple(db.execute("SELECT owner_id, decision, original_reason FROM receipt_reviews").fetchone()) == (1, "accepted", reason)


def test_review_legacy_and_competing_approvals(photo_bot, tmp_path):
    ledger = photo_bot({}).ledger
    path = tmp_path / "old.jpg"
    path.write_bytes(b"original")
    for _ in range(2):
        ledger.add_expense(telegram_user_id=11, beneficiary="Вика", amount=AMOUNT,
                           receipt_path=str(path), status="rejected", rejection_reason="test")
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda i: ledger.review_receipt(i, 1, accept=True)[0], [1, 2]))
    assert sorted(results) == ["accepted", "duplicate"]
    assert ledger.report(**PERIOD)[1:] == (AMOUNT, 1)
    assert register(ledger, photo_sha256=sha256(b"original").hexdigest()).expense_id is None


def test_review_missing_amount_and_similar_payment(photo_bot):
    bot = photo_bot({})
    bot.api = AsyncMock()
    register(bot.ledger)
    bot.ledger.add_expense(telegram_user_id=11, beneficiary="Вика", amount=None,
                           status="rejected", rejection_reason="нет суммы")
    review_click(bot, "owner:accept:2")
    assert "/accept 2" in bot.send_message.await_args.args[1]
    asyncio.run(bot.handle_update({"message": {
        "chat": {"id": 1}, "from": {"id": 1}, "message_id": 9, "text": "/accept 2 125,50",
    }}))
    def yes():
        return bot.send_message.await_args.args[2]["inline_keyboard"][0][0]["callback_data"]
    assert yes() == "owner:accept:2:12550"
    review_click(bot, yes())
    assert bot.ledger.get_expense(2).status == "rejected"
    assert yes() == "owner:separate:2:12550"
    review_click(bot, yes())
    assert bot.ledger.report(**PERIOD)[1:] == (2 * AMOUNT, 2)


def test_review_after_corrected_resubmission(photo_bot):
    ledger = photo_bot({}).ledger
    register(ledger, status="rejected", rejection_reason="test", reference_digest="reference")
    register(ledger, message_id=53, file_unique_id="new", photo_sha256="new", reference_digest="reference")
    assert ledger.review_receipt(1, 1, accept=True) == ("duplicate", 2)
    assert ledger.report(**PERIOD)[1:] == (AMOUNT, 1)
