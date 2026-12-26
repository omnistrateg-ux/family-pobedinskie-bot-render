from __future__ import annotations

import hashlib
import logging
import re
import sqlite3
import unicodedata
import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

from .advances import parse_advance
from .money import kopecks


LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class Expense:
    id: int
    created_at: str
    telegram_user_id: int
    beneficiary: str
    amount: Decimal | None
    merchant: str | None
    category: str | None
    vehicle: str | None
    payment_method: str | None
    note: str | None
    receipt_path: str | None
    receipt_group: str | None
    rejection_reason: str | None
    refunded: Decimal
    status: str

    @property
    def net_amount(self) -> Decimal | None:
        return None if self.amount is None else max(self.amount - self.refunded, Decimal("0"))


@dataclass(frozen=True)
class CashMovement:
    id: int
    created_at: str
    telegram_user_id: int
    kind: str
    amount: Decimal
    reference_expense_id: int | None
    note: str | None
    status: str


@dataclass(frozen=True)
class BotUser:
    telegram_user_id: int
    role: str
    display_name: str
    beneficiary: str | None
    active: bool


@dataclass(frozen=True)
class ReceiptItemRow:
    expense_id: int
    name: str
    quantity: Decimal | None
    unit_price: Decimal | None
    total: Decimal | None


@dataclass(frozen=True)
class PhotoReceiptResult:
    expense_id: int | None
    possible_duplicate: bool = False


class _KopeckSum:
    """Accumulate in Python integers and return text to avoid SQLite's int64 limit."""

    def __init__(self) -> None:
        self.total = 0

    def step(self, value: int | None) -> None:
        if value is not None:
            self.total += value

    def finalize(self) -> str:
        return str(self.total)


def sender_label(name: str | None) -> str:
    name = (name or "").strip()
    if not any(c.isalpha() for c in name) or name.casefold() in {"водитель", "unknown", "неизвестно"}:
        return "Отправитель не определён"
    return name


class Ledger:
    def __init__(self, path: Path):
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._initialize()

    def connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path)
        connection.row_factory = sqlite3.Row
        connection.create_aggregate("kopeck_sum", 1, _KopeckSum)
        return connection

    def _initialize(self) -> None:
        with self.connect() as connection:
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS expenses (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    created_at TEXT NOT NULL,
                    telegram_user_id INTEGER NOT NULL,
                    beneficiary TEXT NOT NULL,
                    amount_kopecks INTEGER,
                    merchant TEXT,
                    category TEXT,
                    vehicle TEXT,
                    payment_method TEXT,
                    note TEXT,
                    receipt_path TEXT,
                    receipt_group TEXT,
                    rejection_reason TEXT,
                    refunded_kopecks INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'pending'
                );

                CREATE TABLE IF NOT EXISTS cash_movements (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    created_at TEXT NOT NULL,
                    telegram_user_id INTEGER NOT NULL,
                    kind TEXT NOT NULL,
                    amount_kopecks INTEGER NOT NULL,
                    reference_expense_id INTEGER,
                    note TEXT,
                    status TEXT NOT NULL DEFAULT 'confirmed'
                );

                CREATE TABLE IF NOT EXISTS bot_users (
                    telegram_user_id INTEGER PRIMARY KEY,
                    role TEXT NOT NULL,
                    display_name TEXT NOT NULL,
                    beneficiary TEXT,
                    active INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS invites (
                    code TEXT PRIMARY KEY,
                    beneficiary TEXT NOT NULL,
                    role TEXT NOT NULL DEFAULT 'driver',
                    created_by INTEGER NOT NULL,
                    created_at TEXT NOT NULL,
                    used_by INTEGER,
                    used_at TEXT
                );

                CREATE TABLE IF NOT EXISTS receipt_items (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    expense_id INTEGER NOT NULL,
                    name TEXT NOT NULL,
                    quantity TEXT,
                    unit_price_kopecks INTEGER,
                    total_kopecks INTEGER,
                    FOREIGN KEY(expense_id) REFERENCES expenses(id)
                );

                CREATE TABLE IF NOT EXISTS receipt_references (
                    expense_id INTEGER PRIMARY KEY REFERENCES expenses(id),
                    digest TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS receipt_reference_lookup ON receipt_references(digest);

                CREATE TABLE IF NOT EXISTS receipt_reviews (
                    expense_id INTEGER PRIMARY KEY REFERENCES expenses(id),
                    photo_sha256 TEXT,
                    file_unique_id TEXT,
                    original_reason TEXT,
                    owner_id INTEGER,
                    decision TEXT,
                    reviewed_at TEXT
                );

                CREATE TABLE IF NOT EXISTS rejected_photo_messages (
                    chat_id INTEGER NOT NULL,
                    message_id INTEGER NOT NULL,
                    expense_id INTEGER NOT NULL REFERENCES expenses(id),
                    PRIMARY KEY(chat_id, message_id)
                );

                CREATE TABLE IF NOT EXISTS receipt_photo_keys (
                    expense_id INTEGER PRIMARY KEY REFERENCES expenses(id),
                    chat_id INTEGER,
                    message_id INTEGER,
                    file_unique_id TEXT UNIQUE,
                    photo_sha256 TEXT NOT NULL UNIQUE,
                    UNIQUE(chat_id, message_id)
                );

                CREATE TABLE IF NOT EXISTS finance_events (
                    event_key TEXT PRIMARY KEY NOT NULL
                );

                CREATE TABLE IF NOT EXISTS imported_records (
                    source_key TEXT PRIMARY KEY,
                    source_name TEXT NOT NULL,
                    source_row INTEGER NOT NULL,
                    record_type TEXT NOT NULL,
                    record_id INTEGER NOT NULL,
                    imported_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS owner_messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    created_at TEXT NOT NULL,
                    telegram_user_id INTEGER NOT NULL,
                    text TEXT NOT NULL,
                    receipt_id INTEGER,
                    is_instruction INTEGER NOT NULL DEFAULT 0,
                    FOREIGN KEY(receipt_id) REFERENCES expenses(id)
                );

                CREATE INDEX IF NOT EXISTS idx_imported_records_source
                    ON imported_records(source_name, record_type, record_id);
                CREATE INDEX IF NOT EXISTS idx_expenses_created_at
                    ON expenses(created_at);
                CREATE INDEX IF NOT EXISTS idx_expenses_beneficiary
                    ON expenses(beneficiary);
                CREATE INDEX IF NOT EXISTS idx_expenses_merchant_amount
                    ON expenses(amount_kopecks)
                    WHERE merchant IS NOT NULL;
                CREATE INDEX IF NOT EXISTS idx_receipt_items_expense
                    ON receipt_items(expense_id);
                CREATE INDEX IF NOT EXISTS idx_owner_messages_created_at
                    ON owner_messages(created_at);
                """
            )
            connection.execute("BEGIN IMMEDIATE")
            import_columns = {
                row["name"] for row in connection.execute("PRAGMA table_info(imported_records)")
            }
            if "extra_identity" not in import_columns:
                connection.execute("ALTER TABLE imported_records ADD COLUMN extra_identity TEXT")
            self._migrate_import_dates(connection)
            expense_columns = {
                str(row["name"])
                for row in connection.execute("PRAGMA table_info(expenses)").fetchall()
            }
            if "receipt_group" not in expense_columns:
                connection.execute("ALTER TABLE expenses ADD COLUMN receipt_group TEXT")
            if "refunded_kopecks" not in expense_columns:
                connection.execute(
                    "ALTER TABLE expenses ADD COLUMN refunded_kopecks "
                    "INTEGER NOT NULL DEFAULT 0"
                )
            if "note" not in expense_columns:
                connection.execute("ALTER TABLE expenses ADD COLUMN note TEXT")
            if "vehicle" not in expense_columns:
                connection.execute("ALTER TABLE expenses ADD COLUMN vehicle TEXT")
            if "payment_method" not in expense_columns:
                connection.execute("ALTER TABLE expenses ADD COLUMN payment_method TEXT")
            if "rejection_reason" not in expense_columns:
                connection.execute("ALTER TABLE expenses ADD COLUMN rejection_reason TEXT")
            invite_columns = {
                str(row["name"])
                for row in connection.execute("PRAGMA table_info(invites)").fetchall()
            }
            if "role" not in invite_columns:
                connection.execute(
                    "ALTER TABLE invites ADD COLUMN role TEXT NOT NULL DEFAULT 'driver'"
                )
            connection.execute(
                """
                UPDATE expenses
                SET receipt_group = 'legacy-' || id
                WHERE receipt_group IS NULL
                """
            )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_expenses_receipt_group
                    ON expenses(receipt_group)
                """
            )
            # Older recovery code could reopen an explicit rejection on startup.
            connection.execute(
                """
                UPDATE expenses SET status = 'rejected'
                WHERE status = 'pending' AND rejection_reason IS NOT NULL
                """
            )
            # Keep message replay protection for rejected attempts, but release
            # their image keys so a corrected submission can be accounted for.
            connection.execute(
                """
                INSERT OR IGNORE INTO rejected_photo_messages(chat_id, message_id, expense_id)
                SELECT k.chat_id, k.message_id, k.expense_id
                FROM receipt_photo_keys k JOIN expenses e ON e.id = k.expense_id
                WHERE e.status = 'rejected' AND e.rejection_reason IS NOT NULL
                  AND k.chat_id IS NOT NULL AND k.message_id IS NOT NULL
                """
            )
            connection.execute(
                """
                DELETE FROM receipt_photo_keys WHERE expense_id IN (
                    SELECT id FROM expenses WHERE status = 'rejected' AND rejection_reason IS NOT NULL
                )
                """
            )
        self._index_legacy_receipt_photos()

    def _index_legacy_receipt_photos(self) -> None:
        marker = "receipt_photo_hash_backfill_v1"
        with self.connect() as connection:
            if connection.execute(
                "SELECT 1 FROM settings WHERE key = ?", (marker,)
            ).fetchone():
                return
            expenses = connection.execute(
                """
                SELECT id, receipt_path FROM expenses
                WHERE receipt_path IS NOT NULL AND receipt_path != ''
                  AND status != 'awaiting_ocr' AND (status != 'rejected' OR rejection_reason IS NULL)
                  AND id NOT IN (SELECT expense_id FROM receipt_photo_keys)
                ORDER BY CASE status WHEN 'confirmed' THEN 0 WHEN 'pending' THEN 1 ELSE 2 END,
                         id
                """
            ).fetchall()

        hashes = []
        unavailable = 0
        for expense in expenses:
            path = Path(expense["receipt_path"])
            try:
                if not path.is_file():
                    unavailable += 1
                    continue
                with path.open("rb") as photo:
                    digest = hashlib.file_digest(photo, "sha256").hexdigest()
            except OSError:
                unavailable += 1
                continue
            hashes.append((expense["id"], digest))

        with self.connect() as connection:
            connection.executemany(
                """
                INSERT INTO receipt_photo_keys(expense_id, photo_sha256) VALUES (?, ?)
                ON CONFLICT DO NOTHING
                """,
                hashes,
            )
            connection.execute(
                "INSERT INTO settings(key, value) VALUES (?, 'done') ON CONFLICT(key) DO NOTHING",
                (marker,),
            )
        if unavailable:
            LOGGER.warning("Could not index %s unavailable historical receipt photos", unavailable)

    def upsert_user(
        self,
        *,
        telegram_user_id: int,
        role: str,
        display_name: str,
        beneficiary: str | None,
    ) -> None:
        with self.connect() as connection:
            connection.execute(
                """
                INSERT INTO bot_users(
                    telegram_user_id, role, display_name, beneficiary, active, created_at
                ) VALUES (?, ?, ?, ?, 1, ?)
                ON CONFLICT(telegram_user_id) DO UPDATE SET
                    role = excluded.role,
                    display_name = excluded.display_name,
                    beneficiary = excluded.beneficiary,
                    active = 1
                """,
                (
                    telegram_user_id,
                    role,
                    display_name,
                    beneficiary,
                    datetime.now().astimezone().isoformat(timespec="seconds"),
                ),
            )

    def get_user(self, telegram_user_id: int) -> BotUser | None:
        with self.connect() as connection:
            row = connection.execute(
                """
                SELECT telegram_user_id, role, display_name, beneficiary, active
                FROM bot_users WHERE telegram_user_id = ?
                """,
                (telegram_user_id,),
            ).fetchone()
        if not row:
            return None
        return BotUser(
            telegram_user_id=int(row["telegram_user_id"]),
            role=str(row["role"]),
            display_name=sender_label(row["display_name"]),
            beneficiary=str(row["beneficiary"]) if row["beneficiary"] else None,
            active=bool(row["active"]),
        )

    def list_active_users(self) -> list[BotUser]:
        with self.connect() as connection:
            rows = connection.execute(
                """
                SELECT telegram_user_id, role, display_name, beneficiary, active
                FROM bot_users WHERE active = 1 ORDER BY display_name
                """
            ).fetchall()
        return [
            BotUser(
                telegram_user_id=int(row["telegram_user_id"]),
                role=str(row["role"]),
                display_name=sender_label(row["display_name"]),
                beneficiary=str(row["beneficiary"]) if row["beneficiary"] else None,
                active=bool(row["active"]),
            )
            for row in rows
        ]

    def deactivate_user(self, telegram_user_id: int) -> bool:
        with self.connect() as connection:
            cursor = connection.execute(
                "UPDATE bot_users SET active = 0 WHERE telegram_user_id = ?",
                (telegram_user_id,),
            )
            return cursor.rowcount > 0

    def set_user_role(self, telegram_user_id: int, role: str) -> bool:
        with self.connect() as connection:
            cursor = connection.execute(
                "UPDATE bot_users SET role = ?, active = 1 WHERE telegram_user_id = ?",
                (role, telegram_user_id),
            )
            return cursor.rowcount > 0

    def create_invite(
        self, code: str, created_by: int, role: str = "driver"
    ) -> None:
        with self.connect() as connection:
            connection.execute(
                """
                INSERT INTO invites(code, beneficiary, role, created_by, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    code,
                    "Любой",
                    role,
                    created_by,
                    datetime.now().astimezone().isoformat(timespec="seconds"),
                ),
            )

    def redeem_invite(
        self, code: str, *, telegram_user_id: int, display_name: str
    ) -> bool:
        now = datetime.now().astimezone().isoformat(timespec="seconds")
        with self.connect() as connection:
            row = connection.execute(
                "SELECT beneficiary, role, used_by FROM invites WHERE code = ?",
                (code,),
            ).fetchone()
            if not row or row["used_by"] is not None:
                return False
            connection.execute(
                "UPDATE invites SET used_by = ?, used_at = ? WHERE code = ?",
                (telegram_user_id, now, code),
            )
            connection.execute(
                """
                INSERT INTO bot_users(
                    telegram_user_id, role, display_name, beneficiary, active, created_at
                ) VALUES (?, ?, ?, ?, 1, ?)
                ON CONFLICT(telegram_user_id) DO UPDATE SET
                    role = excluded.role,
                    display_name = excluded.display_name,
                    beneficiary = NULL,
                    active = 1
                """,
                (telegram_user_id, str(row["role"]), display_name, None, now),
            )
        return True

    def get_setting(self, key: str) -> str | None:
        with self.connect() as connection:
            row = connection.execute(
                "SELECT value FROM settings WHERE key = ?", (key,)
            ).fetchone()
        return str(row["value"]) if row else None

    def set_setting(self, key: str, value: str) -> None:
        with self.connect() as connection:
            connection.execute(
                """
                INSERT INTO settings(key, value) VALUES(?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (key, value),
            )

    def clear_owner_input(self, owner_id: int) -> None:
        with self.connect() as connection:
            connection.execute(
                "DELETE FROM settings WHERE key IN (?, ?, ?)",
                (
                    f"owner_custom_target:{owner_id}",
                    f"pending_owner_question:{owner_id}",
                    f"pending_owner_sender_question:{owner_id}",
                ),
            )

    def delete_setting(self, key: str) -> None:
        with self.connect() as connection:
            connection.execute("DELETE FROM settings WHERE key = ?", (key,))

    def add_owner_message(
        self,
        *,
        telegram_user_id: int,
        text: str,
        receipt_id: int | None = None,
        is_instruction: bool = False,
        created_at: str | None = None,
    ) -> int:
        with self.connect() as connection:
            cursor = connection.execute(
                """
                INSERT INTO owner_messages(
                    created_at, telegram_user_id, text, receipt_id, is_instruction
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (
                    created_at
                    or datetime.now().astimezone().isoformat(timespec="seconds"),
                    telegram_user_id,
                    text.strip(),
                    receipt_id,
                    int(is_instruction),
                ),
            )
            return int(cursor.lastrowid)

    def owner_message_context(self, limit: int = 100) -> list[dict[str, object]]:
        with self.connect() as connection:
            rows = connection.execute(
                """
                SELECT id, created_at, telegram_user_id, text, receipt_id, is_instruction
                FROM owner_messages ORDER BY id DESC LIMIT ?
                """,
                (limit,),
            ).fetchall()
        return [
            {
                "record_type": "owner_message",
                "message_id": int(row["id"]),
                "created_at": str(row["created_at"]),
                "text": str(row["text"]),
                "receipt_id": int(row["receipt_id"]) if row["receipt_id"] else None,
                "is_instruction": bool(row["is_instruction"]),
            }
            for row in reversed(rows)
        ]

    def owner_instructions(self, limit: int = 50) -> list[str]:
        with self.connect() as connection:
            rows = connection.execute(
                """
                SELECT text FROM owner_messages
                WHERE is_instruction = 1 AND receipt_id IS NULL
                ORDER BY id DESC LIMIT ?
                """,
                (limit,),
            ).fetchall()
        return [str(row["text"]) for row in reversed(rows)]

    @staticmethod
    def _claim_event(connection: sqlite3.Connection, event_key: str) -> bool:
        return connection.execute(
            "INSERT INTO finance_events VALUES (?) ON CONFLICT(event_key) DO NOTHING",
            (event_key,),
        ).rowcount == 1

    def finance_event_seen(self, event_key: str) -> bool:
        with self.connect() as connection:
            return connection.execute(
                "SELECT 1 FROM finance_events WHERE event_key = ?", (event_key,)
            ).fetchone() is not None

    def select_finance_operation(
        self, event_key: str, user_id: int, *, kind: str | None = None,
        refund_id: int | None = None, category: str | None = None,
    ) -> bool:
        cash_key = f"pending_cash_kind:{user_id}"
        refund_key = f"pending_refund_expense:{user_id}"
        with self.connect() as connection:
            if not self._claim_event(connection, event_key):
                return False
            connection.execute("DELETE FROM settings WHERE key IN (?, ?)", (cash_key, refund_key))
            if category is not None:
                connection.execute("DELETE FROM settings WHERE key = ?", (f"pending_children:{user_id}",))
                connection.execute(
                    "INSERT INTO settings(key, value) VALUES (?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (f"pending_beneficiary:{user_id}", category),
                )
            # Opening the refund picker cancels the previous input until a receipt is chosen.
            if kind is not None or refund_id is not None:
                connection.execute(
                    "INSERT INTO settings(key, value) VALUES (?, ?)",
                    (cash_key, kind) if kind is not None else (refund_key, str(refund_id)),
                )
            return True

    def _consume_operation(
        self, connection: sqlite3.Connection, event_key: str, key: str, value: str
    ) -> bool:
        if not self._claim_event(connection, event_key):
            return False
        consumed = connection.execute(
            "DELETE FROM settings WHERE key = ? AND value = ?", (key, value)
        ).rowcount == 1
        if not consumed:
            raise ValueError("Выбранная операция уже завершена или изменилась")
        return True

    def add_expense(
        self,
        *,
        telegram_user_id: int,
        beneficiary: str,
        amount: Decimal | None = None,
        merchant: str | None = None,
        category: str | None = None,
        vehicle: str | None = None,
        payment_method: str | None = None,
        note: str | None = None,
        receipt_path: str | None = None,
        receipt_group: str | None = None,
        rejection_reason: str | None = None,
        status: str = "pending",
        created_at: str | None = None,
        event_key: str | None = None,
    ) -> int | None:
        with self.connect() as connection:
            if event_key is not None and not self._claim_event(connection, event_key):
                return None
            return self._insert_expense(
                connection,
                telegram_user_id=telegram_user_id,
                beneficiary=beneficiary,
                amount_kopecks=kopecks(amount) if amount is not None else None,
                merchant=merchant,
                category=category,
                vehicle=vehicle,
                payment_method=payment_method,
                note=note,
                receipt_path=receipt_path,
                receipt_group=receipt_group or f"expense-{uuid.uuid4().hex}",
                rejection_reason=rejection_reason,
                status=status,
                created_at=(
                    created_at or datetime.now().astimezone().isoformat(timespec="seconds")
                ),
            )

    @staticmethod
    def _insert_expense(
        connection: sqlite3.Connection,
        *,
        telegram_user_id: int,
        beneficiary: str,
        amount_kopecks: int | None,
        merchant: str | None,
        category: str | None,
        vehicle: str | None,
        payment_method: str | None,
        note: str | None,
        receipt_path: str | None,
        receipt_group: str,
        rejection_reason: str | None,
        status: str,
        created_at: str,
    ) -> int:
        cursor = connection.execute(
            """
            INSERT INTO expenses(
                created_at, telegram_user_id, beneficiary, amount_kopecks,
                merchant, category, vehicle, payment_method,
                note, receipt_path, receipt_group, rejection_reason, status
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                created_at, telegram_user_id, beneficiary, amount_kopecks, merchant,
                category, vehicle, payment_method, note, receipt_path, receipt_group,
                rejection_reason, status,
            ),
        )
        return int(cursor.lastrowid)

    @staticmethod
    def _has_photo_receipt(
        connection: sqlite3.Connection,
        *,
        chat_id: int,
        message_id: int,
        telegram_user_id: int,
        file_unique_id: str | None,
        photo_sha256: str | None,
    ) -> bool:
        if connection.execute(
            """
            SELECT 1 FROM rejected_photo_messages WHERE chat_id = ? AND message_id = ?
            UNION ALL
            SELECT 1 FROM receipt_photo_keys
            WHERE (chat_id = ? AND message_id = ?) OR file_unique_id = ? OR photo_sha256 = ?
            LIMIT 1
            """,
            (chat_id, message_id, chat_id, message_id, file_unique_id, photo_sha256),
        ).fetchone():
            return True
        # Older private messages were recorded as sender:message without a chat ID.
        return chat_id == telegram_user_id and connection.execute(
            """
            SELECT 1 FROM expenses
            WHERE receipt_group = ? AND telegram_user_id = ? AND receipt_path IS NOT NULL
            LIMIT 1
            """,
            (f"{telegram_user_id}:{message_id}", telegram_user_id),
        ).fetchone() is not None

    def has_photo_receipt(
        self,
        *,
        chat_id: int,
        message_id: int,
        telegram_user_id: int,
        file_unique_id: str | None,
        photo_sha256: str | None = None,
    ) -> bool:
        with self.connect() as connection:
            return self._has_photo_receipt(
                connection,
                chat_id=chat_id,
                message_id=message_id,
                telegram_user_id=telegram_user_id,
                file_unique_id=file_unique_id,
                photo_sha256=photo_sha256,
            )

    @staticmethod
    def _normalize_merchant(merchant: str) -> str:
        return " ".join(unicodedata.normalize("NFKC", merchant).casefold().split())

    def _has_similar_expense(
        self,
        connection: sqlite3.Connection,
        amount_kopecks: int | None,
        merchant: str | None,
        created_at: str,
        note: str | None,
        vehicle: str | None,
    ) -> bool:
        normalized_merchant = self._normalize_merchant(merchant or "")
        if amount_kopecks is None or not normalized_merchant:
            return False
        matches = connection.execute(
            """
            SELECT merchant, note, vehicle FROM expenses
            WHERE amount_kopecks = ? AND merchant IS NOT NULL AND status != 'rejected'
              AND julianday(created_at) BETWEEN julianday(?) - 1 AND julianday(?)
            """,
            (amount_kopecks, created_at, created_at),
        )
        return any(
            self._normalize_merchant(row["merchant"]) == normalized_merchant
            and not (vehicle and row["vehicle"] and vehicle != row["vehicle"])
            and not (self._normalize_merchant(note or "").startswith("транспондер ")
                     and self._normalize_merchant(row["note"] or "").startswith("транспондер ")
                     and self._normalize_merchant(note) != self._normalize_merchant(row["note"]))
            for row in matches
        )

    def add_photo_receipt(
        self,
        *,
        chat_id: int,
        message_id: int,
        telegram_user_id: int,
        file_unique_id: str | None,
        photo_sha256: str,
        beneficiary: str,
        amount: Decimal | None,
        merchant: str | None,
        category: str | None,
        vehicle: str | None,
        payment_method: str | None,
        note: str | None,
        receipt_path: str,
        rejection_reason: str | None,
        status: str,
        items: tuple[object, ...],
        pending_settings: dict[str, str | None],
        reference_digest: str | None = None,
    ) -> PhotoReceiptResult:
        amount_kopecks = kopecks(amount) if amount is not None else None
        with self.connect() as connection:
            # Serialize the authoritative check and write across connections and processes.
            connection.execute("BEGIN IMMEDIATE")
            if self._has_photo_receipt(
                connection,
                chat_id=chat_id,
                message_id=message_id,
                telegram_user_id=telegram_user_id,
                file_unique_id=file_unique_id,
                photo_sha256=photo_sha256,
            ):
                return PhotoReceiptResult(None)

            created_at = datetime.now().astimezone().isoformat(timespec="seconds")
            if reference_digest and status in {"pending", "confirmed"} and connection.execute(
                """SELECT 1 FROM receipt_references r JOIN expenses e ON e.id=r.expense_id
                   WHERE r.digest=? AND e.amount_kopecks=? AND e.status IN ('confirmed','pending')""",
                (reference_digest, amount_kopecks),
            ).fetchone():
                return PhotoReceiptResult(None)
            possible_duplicate = self._has_similar_expense(
                connection, amount_kopecks, merchant, created_at, note, vehicle
            )
            expense_id = self._insert_expense(
                connection,
                telegram_user_id=telegram_user_id,
                beneficiary=beneficiary,
                amount_kopecks=amount_kopecks,
                merchant=merchant,
                category=category,
                vehicle=vehicle,
                payment_method=payment_method,
                note=note,
                receipt_path=receipt_path,
                receipt_group=f"telegram:{chat_id}:{message_id}",
                rejection_reason=rejection_reason,
                status=status,
                created_at=created_at,
            )
            if status in {"rejected", "awaiting_ocr"}:
                connection.execute(
                    "INSERT INTO rejected_photo_messages VALUES (?, ?, ?)",
                    (chat_id, message_id, expense_id),
                )
                if status == "rejected":
                    connection.execute(
                        """INSERT INTO receipt_reviews
                           (expense_id, photo_sha256, file_unique_id, original_reason)
                           VALUES (?, ?, ?, ?)""",
                        (expense_id, photo_sha256, file_unique_id, rejection_reason),
                    )
                    if reference_digest:
                        connection.execute("INSERT INTO receipt_references VALUES (?, ?)",
                                           (expense_id, reference_digest))
                self._insert_receipt_items(connection, expense_id, items)
                return PhotoReceiptResult(expense_id)
            connection.execute(
                """
                INSERT INTO receipt_photo_keys(
                    expense_id, chat_id, message_id, file_unique_id, photo_sha256
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (expense_id, chat_id, message_id, file_unique_id, photo_sha256),
            )
            self._insert_receipt_items(connection, expense_id, items)
            if reference_digest:
                connection.execute("INSERT INTO receipt_references VALUES (?,?)",
                                   (expense_id, reference_digest))
            connection.executemany(
                "DELETE FROM settings WHERE key = ? AND value = ?",
                pending_settings.items(),
            )
            return PhotoReceiptResult(expense_id, possible_duplicate)

    def review_receipt(
        self, expense_id: int, owner_id: int, *, accept: bool,
        amount: Decimal | None = None, allow_similar: bool = False,
    ) -> tuple[str, int | None]:
        """Resolve the original row and reserve its image in the same transaction."""
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                """SELECT e.*, r.photo_sha256, r.file_unique_id, ref.digest
                   FROM expenses e LEFT JOIN receipt_reviews r ON r.expense_id=e.id
                   LEFT JOIN receipt_references ref ON ref.expense_id=e.id WHERE e.id=?""",
                (expense_id,),
            ).fetchone()
            if not row:
                return "missing", None
            if row["status"] != "rejected":
                return "already" if row["status"] == "confirmed" else "unavailable", None
            if accept:
                value = row["amount_kopecks"]
                if not value:
                    if amount is None:
                        return "amount", None
                    value = kopecks(amount)
                elif amount is not None and value != kopecks(amount):
                    return "mismatch", None
                digest = row["photo_sha256"]
                if not digest and row["receipt_path"]:
                    # Rejections before this release only retained the file on disk.
                    try:
                        with Path(row["receipt_path"]).open("rb") as photo:
                            digest = hashlib.file_digest(photo, "sha256").hexdigest()
                    except OSError:
                        pass
                duplicate = db.execute(
                    """SELECT e.id FROM expenses e
                       LEFT JOIN receipt_photo_keys k ON k.expense_id=e.id
                       LEFT JOIN receipt_references ref ON ref.expense_id=e.id
                       WHERE e.id != ? AND (k.photo_sha256=? OR k.file_unique_id=?
                         OR (ref.digest=? AND e.status IN ('confirmed','pending'))
                         OR (e.receipt_group=? AND e.status IN ('confirmed','pending')))
                       LIMIT 1""",
                    (expense_id, digest, row["file_unique_id"], row["digest"], row["receipt_group"]),
                ).fetchone()
                if duplicate:
                    return "duplicate", duplicate["id"]
                if not allow_similar:
                    similar = db.execute(
                        """SELECT id FROM expenses WHERE status IN ('confirmed','pending')
                           AND telegram_user_id=? AND amount_kopecks=?
                           AND abs(julianday(created_at)-julianday(?)) <= 1 LIMIT 1""",
                        (row["telegram_user_id"], value, row["created_at"]),
                    ).fetchone()
                    if similar:
                        return "similar", similar["id"]
                if digest:
                    db.execute(
                        """INSERT INTO receipt_photo_keys(expense_id, photo_sha256, file_unique_id)
                           VALUES (?, ?, ?) ON CONFLICT(expense_id) DO NOTHING""",
                        (expense_id, digest, row["file_unique_id"]),
                    )
                db.execute(
                    """UPDATE expenses SET status='confirmed', rejection_reason=NULL,
                       amount_kopecks=? WHERE id=? AND status='rejected'""",
                    (value, expense_id),
                )
            else:
                db.execute(
                    """UPDATE expenses SET rejection_reason=COALESCE(rejection_reason,
                       'отклонён владельцем') WHERE id=?""", (expense_id,),
                )
            decision = "accepted" if accept else "kept"
            db.execute(
                """INSERT INTO receipt_reviews(expense_id, original_reason, owner_id, decision, reviewed_at)
                   VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP)
                   ON CONFLICT(expense_id) DO UPDATE SET owner_id=excluded.owner_id,
                   decision=excluded.decision, reviewed_at=excluded.reviewed_at""",
                (expense_id, row["rejection_reason"], owner_id, decision),
            )
            return decision, None

    @staticmethod
    def _import_key_exists(
        connection: sqlite3.Connection,
        source_key: str,
        legacy_keys: tuple[str, ...],
        extra_identity: str | None,
    ) -> bool:
        keys = (source_key, *legacy_keys)
        placeholders = ",".join("?" for _ in keys)
        match = connection.execute(
            f"SELECT source_key, extra_identity FROM imported_records "
            f"WHERE source_key IN ({placeholders}) LIMIT 1",
            keys,
        ).fetchone()
        if match is None:
            return False
        if extra_identity is not None and match["extra_identity"] is None:
            connection.execute(
                "UPDATE imported_records SET extra_identity = ? WHERE source_key = ?",
                (extra_identity, match["source_key"]),
            )
        return True

    def _migrate_import_dates(self, connection: sqlite3.Connection) -> None:
        marker = "import_dates_moscow_v1"
        if connection.execute("SELECT 1 FROM settings WHERE key = ?", (marker,)).fetchone():
            return
        for table, kind in (("expenses", "expense"), ("cash_movements", "cash_movement")):
            rows = connection.execute(
                f"SELECT id, created_at FROM {table} WHERE id IN "
                "(SELECT record_id FROM imported_records WHERE record_type = ?)",
                (kind,),
            ).fetchall()
            for row in rows:
                try:
                    normalized = self.normalize_import_date(row["created_at"])
                except ValueError:
                    LOGGER.warning("Invalid imported date in %s, row %s", table, row["id"])
                    continue
                if normalized != row["created_at"]:
                    connection.execute(
                        f"UPDATE {table} SET created_at = ? WHERE id = ?", (normalized, row["id"])
                    )
        connection.execute("INSERT INTO settings(key, value) VALUES (?, 'done')", (marker,))

    @staticmethod
    def normalize_import_date(value: str) -> str:
        # Restrict Python's ISO parser to timestamps SQLite can also read.
        if not isinstance(value, str) or not re.fullmatch(
            r"[0-9]{4}-[0-9]{2}-[0-9]{2}"
            r"(?:[T ][0-9]{2}:[0-9]{2}(?::[0-9]{2}(?:\.[0-9]+)?)?"
            r"(?:Z|[+-](?:(?:0[0-9]|1[0-3]):[0-5][0-9]|14:00))?)?",
            value,
        ):
            raise ValueError("Ожидается дата в формате ISO 8601")
        timestamp = datetime.fromisoformat(value)
        if timestamp.tzinfo is None:
            return timestamp.replace(tzinfo=ZoneInfo("Europe/Moscow")).isoformat()
        return value

    @staticmethod
    def movement_kopecks(kind: str, amount: object) -> int:
        if kind not in ("opening_balance", "transfer", "accounting", "refund_card"):
            raise ValueError("Неизвестный вид движения денег")
        return kopecks(amount, positive=kind != "opening_balance")

    def import_expense(
        self,
        *,
        source_key: str,
        source_name: str,
        source_row: int,
        created_at: str,
        telegram_user_id: int,
        beneficiary: str,
        amount: Decimal,
        note: str | None,
        occurrence: int | None = None,
        extra_identity: str | None = None,
        legacy_keys: tuple[str, ...] = (),
    ) -> int | None:
        original_date = created_at
        created_at = self.normalize_import_date(created_at)
        amount_kopecks = kopecks(amount)
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if self._import_key_exists(connection, source_key, legacy_keys, extra_identity):
                return None
            # Older keys hashed the original spelling of the amount. Match their
            # stored kopecks, preserving repeated identical rows in one report.
            if occurrence is not None and connection.execute(
                """
                SELECT 1 FROM imported_records i JOIN expenses r ON r.id = i.record_id
                WHERE i.source_name = ? AND i.record_type = 'expense'
                  AND r.telegram_user_id = ? AND r.created_at IN (?, ?) AND r.beneficiary = ?
                  AND r.amount_kopecks = ? AND r.note IS ? AND i.extra_identity IS ?
                LIMIT 1 OFFSET ?
                """,
                (
                    source_name, telegram_user_id, created_at, original_date, beneficiary,
                    amount_kopecks, note, extra_identity, occurrence,
                ),
            ).fetchone():
                return None
            cursor = connection.execute(
                """
                INSERT INTO expenses(
                    created_at, telegram_user_id, beneficiary, amount_kopecks,
                    category, note, receipt_group, status
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'confirmed')
                """,
                (
                    created_at,
                    telegram_user_id,
                    beneficiary,
                    amount_kopecks,
                    beneficiary.lower(),
                    note,
                    f"import-{source_key}",
                ),
            )
            expense_id = int(cursor.lastrowid)
            connection.execute(
                """
                INSERT INTO imported_records(
                    source_key, source_name, source_row, record_type,
                    record_id, imported_at, extra_identity
                ) VALUES (?, ?, ?, 'expense', ?, ?, ?)
                """,
                (
                    source_key,
                    source_name,
                    source_row,
                    expense_id,
                    datetime.now().astimezone().isoformat(timespec="seconds"),
                    extra_identity,
                ),
            )
            return expense_id

    def update_beneficiary(self, expense_id: int, beneficiary: str) -> bool:
        with self.connect() as connection:
            cursor = connection.execute(
                """
                UPDATE expenses
                SET beneficiary = ?,
                    vehicle = CASE WHEN ? = 'Автотранспорт' THEN vehicle END,
                    payment_method = CASE WHEN ? = 'Автотранспорт' THEN payment_method END,
                    status = CASE
                        WHEN amount_kopecks IS NOT NULL
                         AND (
                            ? != 'Автотранспорт'
                            OR (
                                vehicle IS NOT NULL
                                AND (vehicle != 'Mercedes' OR payment_method IS NOT NULL)
                            )
                         )
                        THEN 'confirmed'
                        WHEN amount_kopecks IS NOT NULL THEN 'pending'
                        ELSE 'rejected'
                    END
                WHERE id = ? AND status != 'rejected' AND rejection_reason IS NULL
                """,
                (beneficiary, beneficiary, beneficiary, beneficiary, expense_id),
            )
            return cursor.rowcount == 1

    def update_vehicle(self, expense_id: int, vehicle: str) -> bool:
        with self.connect() as connection:
            cursor = connection.execute(
                """
                UPDATE expenses
                SET vehicle = ?,
                    payment_method = CASE
                        WHEN ? != 'Mercedes' THEN 'personal'
                        WHEN vehicle = 'Mercedes' THEN payment_method
                    END,
                    status = CASE
                        WHEN amount_kopecks IS NOT NULL
                         AND beneficiary != 'Не распределено'
                         AND (? != 'Mercedes' OR (vehicle = 'Mercedes' AND payment_method IS NOT NULL))
                        THEN 'confirmed'
                        WHEN amount_kopecks IS NOT NULL THEN 'pending'
                        ELSE status
                    END
                WHERE id = ? AND status != 'rejected' AND rejection_reason IS NULL
                  AND beneficiary = 'Автотранспорт'
                """,
                (vehicle, vehicle, vehicle, expense_id),
            )
            return cursor.rowcount == 1

    def update_payment_method(self, expense_id: int, payment_method: str) -> bool:
        if payment_method not in {"personal", "company_contract"}:
            raise ValueError("Unknown payment method")
        with self.connect() as connection:
            cursor = connection.execute(
                """
                UPDATE expenses
                SET payment_method = ?,
                    status = CASE
                        WHEN amount_kopecks IS NOT NULL
                         AND beneficiary != 'Не распределено'
                         AND vehicle IS NOT NULL THEN 'confirmed'
                        ELSE status
                    END
                WHERE id = ? AND status != 'rejected' AND rejection_reason IS NULL
                  AND beneficiary = 'Автотранспорт' AND vehicle = 'Mercedes'
                  AND (? != 'company_contract' OR refunded_kopecks = 0)
                """,
                (payment_method, expense_id, payment_method),
            )
            return cursor.rowcount == 1

    def company_contract_report(
        self, *, start_iso: str, end_iso: str
    ) -> tuple[list[Expense], Decimal]:
        with self.connect() as connection:
            rows = connection.execute(
                """
                SELECT * FROM expenses
                WHERE status = 'confirmed'
                  AND payment_method = 'company_contract'
                  AND vehicle = 'Mercedes'
                  AND datetime(created_at) >= datetime(?)
                  AND datetime(created_at) < datetime(?)
                ORDER BY created_at, id
                """,
                (start_iso, end_iso),
            ).fetchall()
        expenses = [self._expense_from_row(row) for row in rows]
        total = sum(
            (expense.net_amount or Decimal("0") for expense in expenses),
            Decimal("0"),
        )
        return expenses, total

    def recover_unallocated_receipts(self) -> list[Expense]:
        with self.connect() as connection:
            connection.execute(
                """
                UPDATE expenses
                SET status = 'pending'
                WHERE status = 'rejected'
                  AND rejection_reason IS NULL
                  AND beneficiary = 'Не распределено'
                  AND amount_kopecks IS NOT NULL
                """
            )
            rows = connection.execute(
                """
                SELECT * FROM expenses
                WHERE status = 'pending'
                  AND rejection_reason IS NULL
                  AND beneficiary = 'Не распределено'
                  AND amount_kopecks IS NOT NULL
                ORDER BY id
                """
            ).fetchall()
        return [self._expense_from_row(row) for row in rows]

    def update_recognition(
        self,
        expense_id: int,
        *,
        amount: Decimal | None,
        merchant: str | None,
        category: str | None,
    ) -> None:
        amount_kopecks = kopecks(amount) if amount is not None else None
        with self.connect() as connection:
            connection.execute(
                """
                UPDATE expenses
                SET amount_kopecks = ?, merchant = ?, category = ?
                WHERE id = ?
                """,
                (amount_kopecks, merchant, category, expense_id),
            )

    def replace_receipt_items(
        self,
        expense_id: int,
        items: list[object] | tuple[object, ...],
    ) -> None:
        with self.connect() as connection:
            connection.execute(
                "DELETE FROM receipt_items WHERE expense_id = ?", (expense_id,)
            )
            self._insert_receipt_items(connection, expense_id, items)

    @staticmethod
    def _insert_receipt_items(
        connection: sqlite3.Connection,
        expense_id: int,
        items: list[object] | tuple[object, ...],
    ) -> None:
        def money_kopecks(value: object) -> int | None:
            if value is None:
                return None
            return kopecks(value, positive=False)

        for item in items:
            name = str(getattr(item, "name", "") or "").strip()
            if not name:
                continue
            quantity = getattr(item, "quantity", None)
            connection.execute(
                """
                INSERT INTO receipt_items(
                    expense_id, name, quantity, unit_price_kopecks, total_kopecks
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (
                    expense_id,
                    name,
                    str(quantity) if quantity is not None else None,
                    money_kopecks(getattr(item, "unit_price", None)),
                    money_kopecks(getattr(item, "total", None)),
                ),
            )

    def receipt_items(self, expense_id: int) -> list[ReceiptItemRow]:
        with self.connect() as connection:
            rows = connection.execute(
                """
                SELECT expense_id, name, quantity, unit_price_kopecks, total_kopecks
                FROM receipt_items WHERE expense_id = ? ORDER BY id
                """,
                (expense_id,),
            ).fetchall()
        return [
            ReceiptItemRow(
                expense_id=int(row["expense_id"]),
                name=str(row["name"]),
                quantity=(
                    Decimal(str(row["quantity"]))
                    if row["quantity"] is not None
                    else None
                ),
                unit_price=(
                    Decimal(int(row["unit_price_kopecks"])) / 100
                    if row["unit_price_kopecks"] is not None
                    else None
                ),
                total=(
                    Decimal(int(row["total_kopecks"])) / 100
                    if row["total_kopecks"] is not None
                    else None
                ),
            )
            for row in rows
        ]

    def expenses_missing_receipt_items(self) -> list[Expense]:
        with self.connect() as connection:
            rows = connection.execute(
                """
                SELECT expenses.*
                FROM expenses
                WHERE expenses.status = 'confirmed'
                  AND expenses.receipt_path IS NOT NULL
                  AND NOT EXISTS (
                      SELECT 1 FROM receipt_items
                      WHERE receipt_items.expense_id = expenses.id
                  )
                ORDER BY expenses.id
                """
            ).fetchall()
        return [self._expense_from_row(row) for row in rows]

    def finance_question_context(
        self,
        *,
        receipt_id: int | None = None,
        start_iso: str | None = None,
        end_iso: str | None = None,
        limit: int = 500,
    ) -> list[dict[str, object]]:
        filters = ["expenses.status = 'confirmed'"]
        params: list[object] = []
        if receipt_id is not None:
            filters.append("expenses.id = ?")
            params.append(receipt_id)
        if start_iso is not None:
            filters.append("datetime(expenses.created_at) >= datetime(?)")
            params.append(start_iso)
        if end_iso is not None:
            filters.append("datetime(expenses.created_at) < datetime(?)")
            params.append(end_iso)
        where = " AND ".join(filters)
        with self.connect() as connection:
            connection.execute("BEGIN")
            rows = connection.execute(
                f"""
                SELECT expenses.*, bot_users.display_name AS sender_name
                FROM expenses
                LEFT JOIN bot_users
                  ON bot_users.telegram_user_id = expenses.telegram_user_id
                WHERE {where}
                ORDER BY expenses.created_at DESC, expenses.id DESC LIMIT ?
                """,
                [*params, limit],
            ).fetchall()
            result: list[dict[str, object]] = []
            for row in rows:
                expense = self._expense_from_row(row)
                item_rows = connection.execute(
                    """
                    SELECT name, quantity, unit_price_kopecks, total_kopecks
                    FROM receipt_items WHERE expense_id = ? ORDER BY id
                    """,
                    (expense.id,),
                ).fetchall()
                result.append(
                    {
                        "record_type": "expense",
                        "receipt_id": expense.id,
                        "created_at": expense.created_at,
                        "sender_telegram_id": expense.telegram_user_id,
                        "sender": sender_label(row["sender_name"]),
                        "beneficiary": expense.beneficiary,
                        "gross_amount": str(expense.amount) if expense.amount is not None else None,
                        "refunded": str(expense.refunded),
                        "amount": str(expense.net_amount) if expense.net_amount is not None else None,
                        "merchant": expense.merchant,
                        "category": expense.category,
                        "vehicle": expense.vehicle,
                        "payment_method": expense.payment_method,
                        "note": expense.note,
                        "items": [
                            {
                                "name": str(item["name"]),
                                "quantity": item["quantity"],
                                "unit_price": (
                                    str(Decimal(int(item["unit_price_kopecks"])) / 100)
                                    if item["unit_price_kopecks"] is not None
                                    else None
                                ),
                                "total": (
                                    str(Decimal(int(item["total_kopecks"])) / 100)
                                    if item["total_kopecks"] is not None
                                    else None
                                ),
                            }
                            for item in item_rows
                        ],
                    }
                )
            if receipt_id is None and (limit == 0 or len(result) == limit):
                # Detail limits keep the prompt small. Aggregate the complete period.
                totals = connection.execute(
                    f"""
                    SELECT expenses.created_at, expenses.beneficiary, expenses.category,
                           expenses.payment_method, bot_users.display_name AS sender,
                           expenses.telegram_user_id AS sender_telegram_id,
                           expenses.amount_kopecks, expenses.refunded_kopecks,
                           expenses.amount_kopecks - expenses.refunded_kopecks AS net
                    FROM expenses LEFT JOIN bot_users
                      ON bot_users.telegram_user_id = expenses.telegram_user_id
                    WHERE {where} AND expenses.amount_kopecks IS NOT NULL
                    """,
                    params,
                )
                summary = self._expense_summary_record(
                    {
                        **dict(row), "record_type": "expense", "sender": sender_label(row["sender"]),
                        "amount": Decimal(row["net"]) / 100,
                        "gross_amount": Decimal(row["amount_kopecks"]) / 100,
                        "refunded": Decimal(row["refunded_kopecks"]) / 100,
                    }
                    for row in totals
                )
                if result or summary["receipt_amounts_by_sender"] or summary["company_contract_count"]:
                    result.insert(0, summary)
            elif receipt_id is None and result:
                result.insert(0, self._expense_summary_record(result))
            if receipt_id is None:
                assistants = connection.execute(
                    "SELECT telegram_user_id, display_name FROM bot_users "
                    "WHERE role = 'assistant' AND active = 1"
                )
                for assistant in assistants:
                    user_id = assistant["telegram_user_id"]
                    result.append({
                        "record_type": "assistant_balance",
                        "sender": sender_label(assistant["display_name"]),
                        "sender_telegram_id": user_id,
                        "current": str(self._balance_at(connection, user_id)),
                        "opening": str(self._balance_at(
                            connection, user_id, start_iso, include_opening=True
                        )) if start_iso else None,
                        "closing": str(self._balance_at(connection, user_id, end_iso)) if end_iso else None,
                    })
                movement_filters = ["cash_movements.status = 'confirmed'"]
                movement_params: list[object] = []
                if start_iso is not None:
                    movement_filters.append("datetime(cash_movements.created_at) >= datetime(?)")
                    movement_params.append(start_iso)
                if end_iso is not None:
                    movement_filters.append("datetime(cash_movements.created_at) < datetime(?)")
                    movement_params.append(end_iso)
                movement_rows = connection.execute(
                    f"""
                    SELECT cash_movements.*, bot_users.display_name AS sender_name
                    FROM cash_movements
                    LEFT JOIN bot_users
                      ON bot_users.telegram_user_id = cash_movements.telegram_user_id
                    WHERE {' AND '.join(movement_filters)}
                    ORDER BY cash_movements.created_at DESC, cash_movements.id DESC
                    LIMIT ?
                    """,
                    [*movement_params, limit],
                ).fetchall()
                if len(movement_rows) == limit:
                    totals = connection.execute(
                        f"""
                        SELECT cash_movements.telegram_user_id, bot_users.display_name,
                               kind, kopeck_sum(amount_kopecks) AS total, COUNT(*) AS count
                        FROM cash_movements LEFT JOIN bot_users
                          ON bot_users.telegram_user_id = cash_movements.telegram_user_id
                        WHERE {' AND '.join(movement_filters)}
                          AND kind IN ('transfer', 'accounting', 'refund_card')
                        GROUP BY cash_movements.telegram_user_id, kind
                        """,
                        movement_params,
                    )
                    result.extend(
                        {
                            "record_type": "cash_movement_summary",
                            "sender_telegram_id": row["telegram_user_id"],
                            "sender": sender_label(row["display_name"]),
                            "kind": row["kind"],
                            "total": str(Decimal(row["total"]) / 100),
                            "count": row["count"],
                        }
                        for row in totals
                    )
                result.extend(
                    {
                        "record_type": "cash_movement",
                        "movement_id": int(row["id"]),
                        "created_at": str(row["created_at"]),
                        "sender_telegram_id": int(row["telegram_user_id"]),
                        "sender": sender_label(row["sender_name"]),
                        "kind": str(row["kind"]),
                        "amount": str(Decimal(int(row["amount_kopecks"])) / 100),
                        "reference_expense_id": row["reference_expense_id"],
                        "note": row["note"],
                    }
                    for row in movement_rows
                )
            result.extend(self.owner_message_context())
        return result

    @staticmethod
    def _expense_summary_record(
        records: Iterable[dict[str, object]],
    ) -> dict[str, object]:
        personal_total = Decimal("0")
        contract_total = Decimal("0")
        personal_count = 0
        contract_count = 0
        groups: dict[str, dict[str, dict[str, object]]] = {
            "by_beneficiary": {},
            "by_category": {},
            "by_sender": {},
        }
        available_months: dict[str, dict[str, object]] = {}
        receipt_amounts: dict[object, dict[str, object]] = {}

        def add_group(group_name: str, key: object, amount: Decimal) -> None:
            label = str(key or "не указано")
            bucket = groups[group_name].setdefault(
                label, {"name": label, "total": Decimal("0"), "count": 0}
            )
            bucket["total"] = Decimal(str(bucket["total"])) + amount
            bucket["count"] = int(bucket["count"]) + 1

        for record in records:
            if record.get("record_type") != "expense" or record.get("amount") is None:
                continue
            amount = Decimal(str(record["amount"]))
            if record.get("payment_method") != "company_contract":
                sender_id = record.get("sender_telegram_id")
                bucket = receipt_amounts.setdefault(sender_id, {
                    "sender_telegram_id": sender_id, "sender": record.get("sender"),
                    "gross_amount": Decimal(0), "refunded": Decimal(0),
                })
                for field in ("gross_amount", "refunded"):
                    bucket[field] = Decimal(str(bucket[field])) + Decimal(str(record.get(field) or 0))
            if amount <= 0:
                continue
            try:
                timestamp = datetime.fromisoformat(str(record.get("created_at")))
                if timestamp.tzinfo is not None:
                    timestamp = timestamp.astimezone(ZoneInfo("Europe/Moscow"))
                month = timestamp.strftime("%Y-%m")
            except ValueError:
                month = ""
            if month:
                month_bucket = available_months.setdefault(
                    month, {"month": month, "total": Decimal("0"), "count": 0}
                )
                month_bucket["total"] = Decimal(str(month_bucket["total"])) + amount
                month_bucket["count"] = int(month_bucket["count"]) + 1
            if record.get("payment_method") == "company_contract":
                contract_total += amount
                contract_count += 1
                continue
            personal_total += amount
            personal_count += 1
            add_group("by_beneficiary", record.get("beneficiary"), amount)
            add_group("by_category", record.get("category"), amount)
            add_group("by_sender", record.get("sender"), amount)

        def serialize(items: dict[str, dict[str, object]]) -> list[dict[str, object]]:
            return [
                {**item, "total": str(item["total"])}
                for item in sorted(items.values(), key=lambda value: str(value["name"]))
            ]

        return {
            "record_type": "expense_summary",
            "personal_expense_total": str(personal_total),
            "personal_expense_count": personal_count,
            "company_contract_total": str(contract_total),
            "company_contract_count": contract_count,
            "by_beneficiary": serialize(groups["by_beneficiary"]),
            "by_category": serialize(groups["by_category"]),
            "by_sender": serialize(groups["by_sender"]),
            "receipt_amounts_by_sender": [
                {**entry, "gross_amount": str(entry["gross_amount"]), "refunded": str(entry["refunded"])}
                for entry in receipt_amounts.values()
            ],
            "available_months": [
                {**item, "total": str(item["total"])}
                for item in sorted(available_months.values(), key=lambda value: str(value["month"]))
            ],
        }

    def month_summary(self) -> list[tuple[str, Decimal, int]]:
        start = datetime.now(ZoneInfo("Europe/Moscow")).replace(
            day=1, hour=0, minute=0, second=0, microsecond=0
        )
        end = (
            start.replace(year=start.year + 1, month=1)
            if start.month == 12 else start.replace(month=start.month + 1)
        )
        with self.connect() as connection:
            rows = connection.execute(
                """
                SELECT beneficiary,
                       COALESCE(kopeck_sum(amount_kopecks - refunded_kopecks), 0) AS total,
                       COUNT(DISTINCT receipt_group) AS count
                FROM expenses
                WHERE datetime(created_at) >= datetime(?) AND datetime(created_at) < datetime(?)
                  AND status = 'confirmed'
                  AND amount_kopecks - refunded_kopecks > 0
                  AND COALESCE(payment_method, 'personal') != 'company_contract'
                GROUP BY beneficiary
                ORDER BY beneficiary
                """,
                (start.isoformat(), end.isoformat()),
            ).fetchall()
        return [
            (str(row["beneficiary"]), Decimal(int(row["total"])) / 100, int(row["count"]))
            for row in rows
        ]

    @staticmethod
    def _expense_from_row(row: sqlite3.Row) -> Expense:
        amount = (
            Decimal(int(row["amount_kopecks"])) / 100
            if row["amount_kopecks"] is not None
            else None
        )
        return Expense(
            id=int(row["id"]),
            created_at=str(row["created_at"]),
            telegram_user_id=int(row["telegram_user_id"]),
            beneficiary=str(row["beneficiary"]),
            amount=amount,
            merchant=str(row["merchant"]) if row["merchant"] else None,
            category=str(row["category"]) if row["category"] else None,
            vehicle=str(row["vehicle"]) if row["vehicle"] else None,
            payment_method=(
                str(row["payment_method"]) if row["payment_method"] else None
            ),
            note=str(row["note"]) if row["note"] else None,
            receipt_path=str(row["receipt_path"]) if row["receipt_path"] else None,
            receipt_group=str(row["receipt_group"]) if row["receipt_group"] else None,
            rejection_reason=(
                str(row["rejection_reason"]) if row["rejection_reason"] else None
            ),
            refunded=Decimal(int(row["refunded_kopecks"] or 0)) / 100,
            status=str(row["status"]),
        )

    def report(
        self,
        *,
        start_iso: str,
        end_iso: str,
        telegram_user_id: int | None = None,
        drivers_only: bool = False,
        limit: int = 20,
    ) -> tuple[list[Expense], Decimal, int]:
        filters = [
            "datetime(created_at) >= datetime(?)",
            "datetime(created_at) < datetime(?)",
            "status = 'confirmed'",
            "amount_kopecks - refunded_kopecks > 0",
            "COALESCE(payment_method, 'personal') != 'company_contract'",
        ]
        params: list[object] = [start_iso, end_iso]
        if telegram_user_id is not None:
            filters.append("telegram_user_id = ?")
            params.append(telegram_user_id)
        elif drivers_only:
            filters.append(
                "telegram_user_id IN "
                "(SELECT telegram_user_id FROM bot_users WHERE role = 'driver')"
            )
        where = " AND ".join(filters)
        with self.connect() as connection:
            summary = connection.execute(
                f"""
                SELECT COALESCE(kopeck_sum(amount_kopecks - refunded_kopecks), 0) AS total,
                       COUNT(DISTINCT receipt_group) AS count
                FROM expenses WHERE {where}
                """,
                params,
            ).fetchone()
            rows = connection.execute(
                f"""
                SELECT * FROM expenses
                WHERE {where}
                ORDER BY created_at DESC, id DESC
                LIMIT ?
                """,
                [*params, limit],
            ).fetchall()
        total = Decimal(int(summary["total"])) / 100 if summary else Decimal("0")
        count = int(summary["count"]) if summary else 0
        return [self._expense_from_row(row) for row in rows], total, count

    def get_expense(self, expense_id: int) -> Expense | None:
        with self.connect() as connection:
            row = connection.execute(
                "SELECT * FROM expenses WHERE id = ?", (expense_id,)
            ).fetchone()
        return self._expense_from_row(row) if row else None

    def receipt_page(
        self, *, rejected_only: bool, before_id: int, start: int, end: int, limit: int
    ) -> list[Expense]:
        """Browse saved records independently of the confirmed-only accounting queries."""
        filters = []
        params = []
        if rejected_only:
            filters.append("status = 'rejected'")
        if before_id:
            filters.append("id < ?")
            params.append(before_id)
        if end:
            filters.append("datetime(created_at) >= datetime(?, 'unixepoch') AND datetime(created_at) < datetime(?, 'unixepoch')")
            params.extend((start, end))
        where = " WHERE " + " AND ".join(filters) if filters else ""
        with self.connect() as connection:
            rows = connection.execute(
                f"SELECT * FROM expenses{where} ORDER BY id DESC LIMIT ?", [*params, limit]
            ).fetchall()
        return [self._expense_from_row(row) for row in rows]

    def recent_expenses(self, telegram_user_id: int, limit: int = 10) -> list[Expense]:
        with self.connect() as connection:
            rows = connection.execute(
                """
                SELECT * FROM expenses
                WHERE telegram_user_id = ? AND status = 'confirmed'
                  AND amount_kopecks IS NOT NULL
                  AND amount_kopecks - refunded_kopecks > 0
                  AND COALESCE(payment_method, 'personal') != 'company_contract'
                ORDER BY created_at DESC, id DESC LIMIT ?
                """,
                (telegram_user_id, limit),
            ).fetchall()
        return [self._expense_from_row(row) for row in rows]

    def add_cash_movement(
        self,
        *,
        telegram_user_id: int,
        kind: str,
        amount: Decimal,
        reference_expense_id: int | None = None,
        note: str | None = None,
        created_at: str | None = None,
        event_key: str | None = None,
    ) -> int | None:
        with self.connect() as connection:
            if event_key is not None and not self._consume_operation(
                connection, event_key, f"pending_cash_kind:{telegram_user_id}", kind
            ):
                return None
            cursor = connection.execute(
                """
                INSERT INTO cash_movements(
                    created_at, telegram_user_id, kind, amount_kopecks,
                    reference_expense_id, note, status
                ) VALUES (?, ?, ?, ?, ?, ?, 'confirmed')
                """,
                (
                    created_at
                    or datetime.now().astimezone().isoformat(timespec="seconds"),
                    telegram_user_id,
                    kind,
                    self.movement_kopecks(kind, amount),
                    reference_expense_id,
                    note,
                ),
            )
            return int(cursor.lastrowid)

    def import_cash_movement(
        self,
        *,
        source_key: str,
        source_name: str,
        source_row: int,
        created_at: str,
        telegram_user_id: int,
        kind: str,
        amount: Decimal,
        note: str | None,
        occurrence: int | None = None,
        extra_identity: str | None = None,
        legacy_keys: tuple[str, ...] = (),
    ) -> int | None:
        original_date = created_at
        created_at = self.normalize_import_date(created_at)
        amount_kopecks = self.movement_kopecks(kind, amount)
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if self._import_key_exists(connection, source_key, legacy_keys, extra_identity):
                return None
            # Older keys hashed the original spelling of the amount. Match their
            # stored kopecks, preserving repeated identical rows in one report.
            if occurrence is not None and connection.execute(
                """
                SELECT 1 FROM imported_records i JOIN cash_movements r ON r.id = i.record_id
                WHERE i.source_name = ? AND i.record_type = 'cash_movement'
                  AND r.telegram_user_id = ? AND r.created_at IN (?, ?) AND r.kind = ?
                  AND r.amount_kopecks = ? AND r.note IS ? AND i.extra_identity IS ?
                LIMIT 1 OFFSET ?
                """,
                (
                    source_name, telegram_user_id, created_at, original_date, kind,
                    amount_kopecks, note, extra_identity, occurrence,
                ),
            ).fetchone():
                return None
            cursor = connection.execute(
                """
                INSERT INTO cash_movements(
                    created_at, telegram_user_id, kind, amount_kopecks,
                    note, status
                ) VALUES (?, ?, ?, ?, ?, 'confirmed')
                """,
                (
                    created_at,
                    telegram_user_id,
                    kind,
                    amount_kopecks,
                    note,
                ),
            )
            movement_id = int(cursor.lastrowid)
            connection.execute(
                """
                INSERT INTO imported_records(
                    source_key, source_name, source_row, record_type,
                    record_id, imported_at, extra_identity
                ) VALUES (?, ?, ?, 'cash_movement', ?, ?, ?)
                """,
                (
                    source_key,
                    source_name,
                    source_row,
                    movement_id,
                    datetime.now().astimezone().isoformat(timespec="seconds"),
                    extra_identity,
                ),
            )
            return movement_id

    def add_refund(
        self,
        *,
        telegram_user_id: int,
        expense_id: int,
        amount: Decimal,
        event_key: str | None = None,
    ) -> int | None:
        amount_kopecks = kopecks(amount)
        now = datetime.now().astimezone().isoformat(timespec="seconds")
        with self.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if event_key is not None and not self._claim_event(connection, event_key):
                return None
            expense = connection.execute(
                """
                SELECT amount_kopecks, refunded_kopecks FROM expenses
                WHERE id = ? AND telegram_user_id = ? AND status = 'confirmed'
                  AND COALESCE(payment_method, 'personal') != 'company_contract'
                """,
                (expense_id, telegram_user_id),
            ).fetchone()
            error = None
            if not expense or expense["amount_kopecks"] is None:
                error = "Исходный чек не найден"
            else:
                remaining = int(expense["amount_kopecks"]) - int(expense["refunded_kopecks"] or 0)
                if amount_kopecks > remaining:
                    error = f"Возврат больше остатка по чеку ({Decimal(remaining) / 100:.2f} ₽)"
            if error:
                # A rejected Telegram message must never become a future income.
                # Only its event key has been written. Keep the selection for correction.
                if event_key is not None:
                    connection.commit()
                raise ValueError(error)
            if event_key is not None:
                consumed = connection.execute(
                    "DELETE FROM settings WHERE key = ? AND value = ?",
                    (f"pending_refund_expense:{telegram_user_id}", str(expense_id)),
                )
                if not consumed.rowcount:
                    raise ValueError("Выбранная операция уже завершена или изменилась")
            cursor = connection.execute(
                """
                INSERT INTO cash_movements(
                    created_at, telegram_user_id, kind, amount_kopecks,
                    reference_expense_id, status
                ) VALUES (?, ?, 'refund_card', ?, ?, 'confirmed')
                """,
                (now, telegram_user_id, amount_kopecks, expense_id),
            )
            connection.execute(
                "UPDATE expenses SET refunded_kopecks = refunded_kopecks + ? WHERE id = ?",
                (amount_kopecks, expense_id),
            )
            return int(cursor.lastrowid)

    def assistant_balance(self, telegram_user_id: int) -> Decimal:
        with self.connect() as connection:
            connection.execute("BEGIN")
            return self._balance_at(connection, telegram_user_id)

    @staticmethod
    def _balance_at(
        connection: sqlite3.Connection, user_id: int, boundary: str | None = None,
        *, include_opening: bool = False,
    ) -> Decimal:
        # A snapshot replaces prior history. At the start of a period it applies
        # before transactions at the same instant, at the end it belongs to the next period.
        comparison = "<=" if include_opening else "<"
        snapshot = connection.execute(
            f"""
            SELECT created_at, amount_kopecks FROM cash_movements
            WHERE telegram_user_id = ? AND status = 'confirmed' AND kind = 'opening_balance'
              AND (? IS NULL OR datetime(created_at) {comparison} datetime(?))
            ORDER BY datetime(created_at) DESC, id DESC LIMIT 1
            """,
            (user_id, boundary, boundary),
        ).fetchone()
        since = snapshot["created_at"] if snapshot else None
        total = int(snapshot["amount_kopecks"]) if snapshot else 0
        for table, sign, condition in (
            ("cash_movements", 1, "kind IN ('transfer', 'accounting', 'refund_card')"),
            ("expenses", -1, "amount_kopecks IS NOT NULL AND COALESCE(payment_method, 'personal') != 'company_contract'"),
        ):
            row = connection.execute(
                f"""
                SELECT kopeck_sum(amount_kopecks) AS total FROM {table}
                WHERE telegram_user_id = ? AND status = 'confirmed' AND {condition}
                  AND (? IS NULL OR datetime(created_at) >= datetime(?))
                  AND (? IS NULL OR datetime(created_at) < datetime(?))
                """,
                (user_id, since, since, boundary, boundary),
            ).fetchone()
            total += sign * int(row["total"] or 0)
        return Decimal(total) / 100

    def assistant_summary(
        self, telegram_user_id: int, start_iso: str, end_iso: str
    ) -> dict[str, Decimal | int]:
        with self.connect() as connection:
            connection.execute("BEGIN")
            opening = self._balance_at(connection, telegram_user_id, start_iso, include_opening=True)
            closing = self._balance_at(connection, telegram_user_id, end_iso)
            current = self._balance_at(connection, telegram_user_id)
            movements = connection.execute(
                """
                SELECT kind, COALESCE(kopeck_sum(amount_kopecks), 0) AS total
                FROM cash_movements
                WHERE telegram_user_id = ? AND status = 'confirmed'
                  AND datetime(created_at) >= datetime(?)
                  AND datetime(created_at) < datetime(?)
                AND kind IN ('transfer', 'accounting', 'refund_card')
                GROUP BY kind
                """,
                (telegram_user_id, start_iso, end_iso),
            ).fetchall()
            expenses = connection.execute(
                """
                SELECT amount_kopecks, note
                FROM expenses
                WHERE telegram_user_id = ? AND status = 'confirmed'
                  AND datetime(created_at) >= datetime(?)
                  AND datetime(created_at) < datetime(?)
                  AND amount_kopecks > 0
                  AND COALESCE(payment_method, 'personal') != 'company_contract'
                """,
                (telegram_user_id, start_iso, end_iso),
            )
            gross = advances = count = 0
            for row in expenses:
                gross += row["amount_kopecks"]
                count += 1
                if parse_advance(row["note"]):
                    advances += row["amount_kopecks"]
        by_kind = {str(row["kind"]): Decimal(int(row["total"])) / 100 for row in movements}
        spent = Decimal(gross) / 100
        return {
            "opening": opening,
            "closing": closing,
            "adjustment": closing - opening - sum(by_kind.values()) + spent,
            "transfer": by_kind.get("transfer", Decimal("0")),
            "accounting": by_kind.get("accounting", Decimal("0")),
            "refund": by_kind.get("refund_card", Decimal("0")),
            "spent": spent,
            "count": count,
            "advances": Decimal(advances) / 100,
            "balance": current,
        }

