"""Owner-only reconciliation of closed Moscow business days."""
from __future__ import annotations

import json
import logging
import time
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING
from uuid import uuid4
from zoneinfo import ZoneInfo

from .database import Ledger
from .money import format_balance, format_rubles

if TYPE_CHECKING:
    from .telegram_api import TelegramBot

MOSCOW = ZoneInfo("Europe/Moscow")
LOG = logging.getLogger(__name__)


def balance_rub(value: int) -> str:
    return format_balance(Decimal(value) / 100)


def check_day(ledger: Ledger, uid: int, day: date, prior: int | None):
    start = datetime.combine(day, datetime.min.time(), MOSCOW)
    bounds = (uid, start.isoformat(), (start + timedelta(days=1)).isoformat())
    issues = []
    with ledger.connect() as db:
        db.execute("BEGIN")
        # Exclude snapshots exactly at midnight so an unexpected reset is visible.
        opening = int(ledger._balance_at(db, uid, bounds[1]) * 100)
        closing = int(ledger._balance_at(db, uid, bounds[2]) * 100)
        window = """telegram_user_id=? AND status='confirmed'
                    AND datetime(created_at)>=datetime(?) AND datetime(created_at)<datetime(?)"""
        movements = db.execute(
            f"SELECT kind, amount_kopecks FROM cash_movements WHERE {window}", bounds
        )
        expected = opening
        for kind, amount in movements:
            if kind in ("accounting", "transfer", "refund_card"):
                expected += amount
            elif kind != "opening_balance":
                issues.append("Неизвестный тип поступления")
        receipts = db.execute(
            f"""SELECT id, amount_kopecks, payment_method, receipt_group
                FROM expenses WHERE {window}""", bounds
        )
        for number, amount, payment, group in receipts:
            if payment == "company_contract":
                continue
            if not amount or amount < 0:
                issues.append(f"Проверьте сумму чека №{number}")
            expected -= amount or 0
            if group and db.execute(
                """SELECT 1 FROM expenses WHERE receipt_group=? AND id<>?
                   AND status='confirmed' LIMIT 1""", (group, number)
            ).fetchone():
                issues.append(f"Повторный идентификатор чека №{number}")
        if prior is not None and prior != opening:
            issues.append(f"Остаток за прошлые дни изменился с {balance_rub(prior)} до {balance_rub(opening)}")
        if expected != closing:
            issues.append(f"По операциям {balance_rub(expected)}, по учёту {balance_rub(closing)}. "
                          f"Разница {format_rubles(Decimal(closing - expected) / 100)}. Проверьте ввод остатка")
    return closing, issues


async def reconcile(bot: TelegramBot, now: datetime) -> None:
    owner = bot.owner_id()
    if not owner:
        return
    last = (now.astimezone(MOSCOW) - timedelta(minutes=5)).date() - timedelta(days=1)
    for user in bot.ledger.list_active_users():
        if user.role != "assistant":
            continue
        uid = user.telegram_user_id
        key = f"assistant_reconciliation:{uid}"
        try:
            # Lease one day at a time. Never hold a SQLite lock during Telegram I/O.
            with bot.ledger.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                row = db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
                state = json.loads(row[0]) if row else {}
                if state.get("until", 0) > time.time():
                    continue
                day = date.fromisoformat(state["next"]) if state else last
                if day > last:
                    continue
                claim = json.dumps(dict(state, next=str(day), until=time.time()+300, token=uuid4().hex))
                db.execute("INSERT OR REPLACE INTO settings(key,value) VALUES(?,?)", (key, claim))
            closing, issues = check_day(bot.ledger, uid, day, state.get("closing"))
            if issues:
                await bot.send_message(
                    owner, f"⚠️ Сверка за {day:%d.%m.%Y} · {user.display_name[:100]}\n"
                    + "\n".join(issues[:10]) + f"\nВсего замечаний — {len(issues)}"
                )
            done = json.dumps({"next": str(day+timedelta(days=1)), "closing": closing})
            with bot.ledger.connect() as db:
                db.execute("UPDATE settings SET value=? WHERE key=? AND value=?", (done, key, claim))
        except Exception:
            LOG.exception("Assistant reconciliation failed, will retry")
