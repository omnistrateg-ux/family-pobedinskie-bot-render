from __future__ import annotations

import asyncio
import csv
import hashlib
import io
import logging
import re
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any
from zoneinfo import ZoneInfo

import httpx

from .advances import HELP as ADVANCE_HELP, parse_advance
from .config import Settings
from .database import Expense, Ledger
from .money import format_balance, format_rubles, kopecks
from .reconciliation import reconcile
from .local_receipts import recognize_receipt_locally
from .openai_receipts import ReceiptData, answer_finance_question, recognize_receipt


LOGGER = logging.getLogger(__name__)
BENEFICIARIES = ("Вика", "Егор", "Марик", "Личное", "Общее", "Автотранспорт")
VEHICLES = ("Infiniti", "Mercedes", "Tank", "Cayenne", "Macan", "Lamborghini", "Бусик")
ASSISTANT_CATEGORIES = (
    "Семья",
    "Обучение",
    "Дача",
    "Красногорск",
    "Офис",
    "Сиделка",
)
MENU_REFRESH_VERSION = "2026-12-13-owner-inline-menu-v2"
MOSCOW_TZ = ZoneInfo("Europe/Moscow")
DUPLICATE_OPERATION_TEXT = "Эта операция уже обработана."
DUPLICATE_RECEIPT_TEXT = "Этот чек уже зарегистрирован."
POSSIBLE_DUPLICATE_TEXT = (
    "\nЗа сутки уже встречались такой продавец и сумма. Проверьте, разные ли это покупки."
)
LIMIT_TEXT = "Исчерпан лимит расходов ключа OpenAI. Проверьте лимит в настройках API."
OUTAGE_TEXT = "Сервис распознавания временно недоступен."


def service_error(error: Exception) -> str:
    if isinstance(error, httpx.HTTPStatusError) and error.response.status_code == 429:
        try:
            code = error.response.json()["error"]["code"]
        except (ValueError, KeyError, TypeError):
            code = None
        if code in {"api_key_spend_limit_exceeded", "insufficient_quota", "billing_hard_limit_reached"}:
            return LIMIT_TEXT
        return "Сервис временно ограничил число запросов. Попробуйте позже."
    return OUTAGE_TEXT


RUSSIAN_MONTHS = (
    (1, ("январь", "января", "январе")),
    (2, ("февраль", "февраля", "феврале")),
    (3, ("март", "марта", "марте")),
    (4, ("апрель", "апреля", "апреле")),
    (5, ("май", "мая", "мае")),
    (6, ("июнь", "июня", "июне")),
    (7, ("июль", "июля", "июле")),
    (8, ("август", "августа", "августе")),
    (9, ("сентябрь", "сентября", "сентябре")),
    (10, ("октябрь", "октября", "октябре")),
    (11, ("ноябрь", "ноября", "ноябре")),
    (12, ("декабрь", "декабря", "декабре")),
)


class TelegramBot:
    def __init__(self, settings: Settings, ledger: Ledger):
        self.settings = settings
        self.ledger = ledger
        self.base_url = f"https://api.telegram.org/bot{settings.telegram_bot_token}"
        self.file_url = f"https://api.telegram.org/file/bot{settings.telegram_bot_token}"
        self.client = httpx.AsyncClient(timeout=60)
        self.offset = 0
        self.username = ""

    async def close(self) -> None:
        await self.client.aclose()

    async def api(self, method: str, **payload: Any) -> dict[str, Any]:
        response = await self.client.post(f"{self.base_url}/{method}", json=payload)
        response.raise_for_status()
        body = response.json()
        if not body.get("ok"):
            raise RuntimeError(f"Telegram API error in {method}: {body.get('description')}")
        return body["result"]

    def owner_id(self) -> int | None:
        if self.settings.admin_telegram_id:
            return self.settings.admin_telegram_id
        stored = self.ledger.get_setting("owner_telegram_id")
        return int(stored) if stored else None

    def is_allowed(self, user_id: int) -> bool:
        if self.owner_id() == user_id:
            return True
        user = self.ledger.get_user(user_id)
        return bool(user and user.active)

    def is_owner(self, user_id: int) -> bool:
        return self.owner_id() == user_id

    @staticmethod
    def selection_keyboard(owner: bool = False) -> dict[str, Any]:
        if owner:
            return {"remove_keyboard": True}
        rows = [
            [{"text": "🧾 Новый чек"}],
            [{"text": "ℹ️ Помощь"}],
        ]
        return {
            "keyboard": rows,
            "resize_keyboard": True,
            "is_persistent": True,
            "input_field_placeholder": "Нажмите «Новый чек»",
        }

    @staticmethod
    def owner_home_keyboard() -> dict[str, Any]:
        return {
            "inline_keyboard": [
                [
                    {"text": "📊 Расходы", "callback_data": "owner:panel"},
                    {"text": "💬 Вопрос", "callback_data": "owner:ask"},
                ]
            ]
        }

    @staticmethod
    def assistant_keyboard() -> dict[str, Any]:
        return {
            "keyboard": [
                [{"text": "Семья"}, {"text": "Обучение"}],
                [{"text": "Дача"}, {"text": "Красногорск"}],
                [{"text": "Офис"}, {"text": "Сиделка"}],
                [{"text": "💳 Получила перевод"}],
                [{"text": "🏢 Взяла из бухгалтерии"}],
                [{"text": "↩️ Возврат на карту"}, {"text": "💰 Мой остаток"}],
            ],
            "resize_keyboard": True,
            "is_persistent": True,
            "input_field_placeholder": "Выберите операцию",
        }

    def keyboard_for(self, user_id: int) -> dict[str, Any]:
        if self.is_owner(user_id):
            return self.owner_home_keyboard()
        user = self.ledger.get_user(user_id)
        if user and user.role == "assistant":
            return self.assistant_keyboard()
        return self.selection_keyboard()

    async def refresh_role_menus_once(self) -> None:
        targets: dict[int, tuple[str, dict[str, Any]]] = {}
        owner_id = self.owner_id()
        if owner_id is not None:
            targets[owner_id] = (
                "Меню владельца обновлено. Отправляйте чек сразу через скрепку.",
                self.owner_home_keyboard(),
            )
        for user in self.ledger.list_active_users():
            if user.role == "assistant":
                text = "Меню обновлено. Выберите графу расхода или операцию с деньгами."
                keyboard = self.assistant_keyboard()
            else:
                text = "Меню обновлено. Для нового чека нажмите «Новый чек»."
                keyboard = self.selection_keyboard()
            targets[user.telegram_user_id] = (text, keyboard)

        for telegram_user_id, (text, keyboard) in targets.items():
            marker = f"menu_refresh:{MENU_REFRESH_VERSION}:{telegram_user_id}"
            if self.ledger.get_setting(marker):
                continue
            try:
                if telegram_user_id == owner_id:
                    await self.send_message(
                        telegram_user_id,
                        "Нижняя панель меню отключена — она больше не будет прыгать.",
                        self.selection_keyboard(True),
                    )
                await self.send_message(telegram_user_id, text, keyboard)
            except (httpx.HTTPError, RuntimeError):
                LOGGER.exception(
                    "Could not refresh menu for Telegram user %s",
                    telegram_user_id,
                )
                continue
            self.ledger.set_setting(marker, "sent")

    async def prompt_unallocated_receipts(self) -> None:
        for expense in self.ledger.recover_unallocated_receipts():
            marker = f"pending_receipt_prompt:{expense.id}"
            if self.ledger.get_setting(marker):
                continue
            try:
                await self.send_message(
                    expense.telegram_user_id,
                    f"Чек №{expense.id} распознан. Выберите, куда его отнести:",
                    self.beneficiary_keyboard(expense.id),
                )
            except (httpx.HTTPError, RuntimeError):
                LOGGER.exception(
                    "Could not request beneficiary for receipt %s",
                    expense.id,
                )
                continue
            self.ledger.set_setting(marker, "sent")

    @staticmethod
    def owner_panel_keyboard() -> dict[str, Any]:
        return {
            "inline_keyboard": [
                [{"text": "📊 Итог за месяц", "callback_data": "owner:report:all:month"}],
                [{"text": "🧾 Все чеки", "callback_data": "owner:browse:0:0:0:0"}],
                [{"text": "❌ Отклонённые чеки", "callback_data": "owner:browse:1:0:0:0"}],
                [{"text": "Последние расходы водителей", "callback_data": "owner:receipts:all:30d"}],
                [{"text": "👤 По отправителю", "callback_data": "owner:drivers"}],
                [
                    {
                        "text": "🏢 Безнал Mercedes",
                        "callback_data": "owner:company_mercedes",
                    }
                ],
                [{"text": "📅 Другой период", "callback_data": "owner:period:all"}],
                [{"text": "👩‍💼 Личный помощник", "callback_data": "owner:assistants"}],
            ]
        }

    @staticmethod
    def new_receipt_keyboard() -> dict[str, Any]:
        return {
            "inline_keyboard": [
                [
                    {"text": "Вика", "callback_data": "choose:Вика"},
                    {"text": "Марик", "callback_data": "choose:Марик"},
                    {"text": "Егор", "callback_data": "choose:Егор"},
                ],
                [
                    {
                        "text": "Несколько детей",
                        "callback_data": "choose:multiple",
                    }
                ],
                [
                    {
                        "text": "Автотранспорт",
                        "callback_data": "choose:Автотранспорт",
                    },
                    {"text": "Личное", "callback_data": "choose:Личное"},
                ],
            ]
        }

    @staticmethod
    def period_keyboard(target: str) -> dict[str, Any]:
        return {
            "inline_keyboard": [
                [
                    {"text": "Сегодня", "callback_data": f"owner:report:{target}:today"},
                    {"text": "7 дней", "callback_data": f"owner:report:{target}:7d"},
                ],
                [
                    {"text": "Текущий месяц", "callback_data": f"owner:report:{target}:month"},
                    {"text": "30 дней", "callback_data": f"owner:report:{target}:30d"},
                ],
                [{"text": "Свой период", "callback_data": f"owner:custom:{target}"}],
                [{"text": "⬅️ Кабинет", "callback_data": "owner:panel"}],
            ]
        }

    @staticmethod
    def children_keyboard() -> dict[str, Any]:
        return {
            "inline_keyboard": [
                [
                    {"text": "Вика + Егор", "callback_data": "children:Вика|Егор"},
                    {"text": "Вика + Марик", "callback_data": "children:Вика|Марик"},
                ],
                [
                    {"text": "Егор + Марик", "callback_data": "children:Егор|Марик"},
                    {
                        "text": "Все трое",
                        "callback_data": "children:Вика|Егор|Марик",
                    },
                ],
            ]
        }

    @staticmethod
    def vehicle_keyboard(expense_id: int | None = None) -> dict[str, Any]:
        prefix = "vehicle" if expense_id is None else f"receipt_vehicle:{expense_id}"
        buttons = [
            {"text": vehicle, "callback_data": f"{prefix}:{vehicle}"}
            for vehicle in VEHICLES
        ]
        return {
            "inline_keyboard": [
                buttons[0:2],
                buttons[2:4],
                buttons[4:6],
                buttons[6:7],
            ]
        }

    @staticmethod
    def payment_method_keyboard(expense_id: int | None = None) -> dict[str, Any]:
        prefix = "payment" if expense_id is None else f"receipt_payment:{expense_id}"
        return {
            "inline_keyboard": [
                [
                    {
                        "text": "💳 Личная оплата",
                        "callback_data": f"{prefix}:personal",
                    }
                ],
                [
                    {
                        "text": "🏢 Безнал по договору",
                        "callback_data": f"{prefix}:company_contract",
                    }
                ],
            ]
        }

    @staticmethod
    def extract_beneficiary(caption: str) -> str | None:
        normalized = caption.lower().replace("ё", "е")
        aliases = {
            "Вика": (r"\bвика\b", r"\bвики\b", r"\bвике\b"),
            "Егор": (r"\bегор\b", r"\bегора\b", r"\bегору\b"),
            "Марик": (r"\bмарик\b", r"\bмарика\b", r"\bмарику\b"),
            "Личное": (r"\bличное\b", r"\bличный\b", r"\bмое\b"),
            "Общее": (r"\bобщее\b", r"\bобщий\b", r"\bсемья\b"),
            "Автотранспорт": (r"\bавтотранспорт\b", r"\bавто\b", r"\bмашина\b"),
        }
        matches = [
            beneficiary
            for beneficiary, patterns in aliases.items()
            if any(re.search(pattern, normalized) for pattern in patterns)
        ]
        return matches[0] if len(matches) == 1 else None

    @staticmethod
    def is_explicit_beneficiary_selection(text: str) -> bool:
        return text.strip() in BENEFICIARIES

    @staticmethod
    def extract_children(caption: str) -> list[str]:
        normalized = caption.lower().replace("ё", "е")
        aliases = {
            "Вика": (r"\bвика\b", r"\bвики\b", r"\bвике\b"),
            "Егор": (r"\bегор\b", r"\bегора\b", r"\bегору\b"),
            "Марик": (r"\bмарик\b", r"\bмарика\b", r"\bмарику\b"),
        }
        return [
            child
            for child, patterns in aliases.items()
            if any(re.search(pattern, normalized) for pattern in patterns)
        ]

    @staticmethod
    def extract_vehicle(text: str) -> str | None:
        normalized = text.lower().replace("ё", "е")
        aliases = {
            "Infiniti": (r"\binfiniti\b", r"\bинфинити\b"),
            "Mercedes": (r"\bmercedes\b", r"\bмерседес\b", r"\bмерс\b"),
            "Tank": (r"\btank\b", r"\bтанк\b"),
            "Cayenne": (r"\bcayenne\b", r"\bкайен\b"),
            "Macan": (r"\bmacan\b", r"\bмакан\b"),
            "Lamborghini": (r"\blamborghini\b", r"\bламборгини\b"),
            "Бусик": (
                r"\bбусик\b",
                r"\bбусика\b",
                r"\bбусике\b",
                r"\bбус\b",
                r"\bмикроавтобус\b",
            ),
        }
        matches = [
            vehicle
            for vehicle, patterns in aliases.items()
            if any(re.search(pattern, normalized) for pattern in patterns)
        ]
        return matches[0] if len(matches) == 1 else None

    @staticmethod
    def extract_payment_method(text: str) -> str | None:
        normalized = text.lower().replace("ё", "е")
        if any(
            phrase in normalized
            for phrase in ("безнал", "по договору", "оплата компании")
        ):
            return "company_contract"
        if any(
            phrase in normalized
            for phrase in ("личная оплата", "оплачено лично", "с карты")
        ):
            return "personal"
        return None

    @staticmethod
    def display_name(message: dict[str, Any]) -> str:
        sender = message.get("from", {})
        name = " ".join(
            part for part in (sender.get("first_name"), sender.get("last_name")) if part
        ).strip()
        return name or sender.get("username") or str(sender.get("id", "Водитель"))

    async def send_message(
        self, chat_id: int, text: str, reply_markup: dict[str, Any] | None = None
    ) -> None:
        payload: dict[str, Any] = {"chat_id": chat_id, "text": text}
        if reply_markup:
            payload["reply_markup"] = reply_markup
        await self.api("sendMessage", **payload)

    async def send_photo(
        self,
        chat_id: int,
        file_id: str,
        caption: str,
        reply_markup: dict[str, Any] | None = None,
    ) -> None:
        payload: dict[str, Any] = {
            "chat_id": chat_id,
            "photo": file_id,
            "caption": caption[:1024],
        }
        if reply_markup:
            payload["reply_markup"] = reply_markup
        await self.api("sendPhoto", **payload)

    async def send_receipt_file(
        self, chat_id: int, file_id: str, caption: str, reply_markup: dict | None = None
    ) -> None:
        await self.api("sendDocument", chat_id=chat_id, document=file_id,
                       caption=caption[:1024], **({"reply_markup": reply_markup} if reply_markup else {}))

    async def send_document_bytes(
        self, chat_id: int, filename: str, content: bytes, caption: str
    ) -> None:
        response = await self.client.post(
            f"{self.base_url}/sendDocument",
            data={"chat_id": str(chat_id), "caption": caption[:1024]},
            files={"document": (filename, io.BytesIO(content), "text/csv")},
        )
        response.raise_for_status()
        body = response.json()
        if not body.get("ok"):
            raise RuntimeError(
                f"Telegram API error in sendDocument: {body.get('description')}"
            )

    @staticmethod
    def receipt_actions_keyboard(expense_id: int, *, rejected: bool = False) -> dict[str, Any]:
        rows = []
        if rejected:
            rows.extend([
                [{"text": "✅ Принять чек вручную", "callback_data": f"owner:accept:{expense_id}"}],
                [{"text": "❌ Оставить отклонённым", "callback_data": f"owner:keep:{expense_id}"}],
            ])
        rows.extend([
            [{"text": "💬 Расшифровать или спросить ИИ", "callback_data": f"owner:ask_receipt:{expense_id}"}],
            [{"text": "❓ Спросить отправителя", "callback_data": f"owner:ask_sender:{expense_id}"}],
        ])
        return {"inline_keyboard": rows}

    async def send_local_photo(self, chat_id: int, path: Path, caption: str) -> None:
        pdf = path.suffix.lower() == ".pdf"
        method, field = ("sendDocument", "document") if pdf else ("sendPhoto", "photo")
        mime = "application/pdf" if pdf else "image/png" if path.suffix.lower() == ".png" else "image/jpeg"
        with path.open("rb") as handle:
            response = await self.client.post(
                f"{self.base_url}/{method}",
                data={"chat_id": str(chat_id), "caption": caption[:1024]},
                files={field: (path.name, handle, mime)},
            )
        response.raise_for_status()
        body = response.json()
        if not body.get("ok"):
            raise RuntimeError(
                f"Telegram API error in {method}: {body.get('description')}"
            )

    def owner_driver_keyboard(self) -> dict[str, Any]:
        drivers = [
            user
            for user in self.ledger.list_active_users()
            if user.role == "driver"
        ]
        rows = [
            [
                {
                    "text": user.display_name,
                    "callback_data": f"owner:driver:{user.telegram_user_id}",
                }
            ]
            for user in drivers
        ]
        rows.extend(
            [
                [{"text": "Все водители", "callback_data": "owner:driver:all"}],
                [{"text": "⬅️ Кабинет", "callback_data": "owner:panel"}],
            ]
        )
        return {"inline_keyboard": rows}

    async def send_owner_driver_overview(self, chat_id: int) -> None:
        start, end, label = self.period_bounds("month")
        drivers = [
            user
            for user in self.ledger.list_active_users()
            if user.role == "driver"
        ]
        lines = ["👤 Расходы по отправителям", f"Период: {label}", ""]
        if not drivers:
            lines.append("Подключённых отправителей пока нет.")
        for driver in drivers:
            _, total, count = self.ledger.report(
                start_iso=start.isoformat(timespec="seconds"),
                end_iso=end.isoformat(timespec="seconds"),
                telegram_user_id=driver.telegram_user_id,
                limit=0,
            )
            lines.append(
                f"{driver.display_name}: {total:,.2f} ₽ · чеков: {count}".replace(
                    ",", " "
                )
            )
        lines.append("\nНажмите имя, чтобы выбрать другой период или открыть чеки.")
        await self.send_message(
            chat_id,
            "\n".join(lines),
            self.owner_driver_keyboard(),
        )

    @staticmethod
    def period_bounds(code: str) -> tuple[datetime, datetime, str]:
        now = datetime.now(MOSCOW_TZ)
        today = now.replace(hour=0, minute=0, second=0, microsecond=0)
        end = today + timedelta(days=1)
        if code == "today":
            return today, end, today.strftime("%d.%m.%Y")
        if code == "7d":
            start = today - timedelta(days=6)
            return start, end, f"{start:%d.%m.%Y}–{today:%d.%m.%Y}"
        if code == "month":
            start = today.replace(day=1)
            return start, end, f"{start:%d.%m.%Y}–{today:%d.%m.%Y}"
        if code == "30d":
            start = today - timedelta(days=29)
            return start, end, f"{start:%d.%m.%Y}–{today:%d.%m.%Y}"
        raise ValueError(f"Unknown period: {code}")

    @staticmethod
    def question_period_bounds(
        text: str, *, now: datetime | None = None
    ) -> tuple[datetime, datetime, str] | None:
        current = (now or datetime.now(MOSCOW_TZ)).astimezone(MOSCOW_TZ)
        today = current.replace(hour=0, minute=0, second=0, microsecond=0)
        normalized = text.lower().replace("ё", "е")
        if "сегодня" in normalized:
            return today, today + timedelta(days=1), f"сегодня, {today:%d.%m.%Y}"
        if re.search(r"\bпозавчера(?:шн\w*)?\b", normalized):
            day = today - timedelta(days=2)
            return day, day + timedelta(days=1), f"позавчера, {day:%d.%m.%Y}"
        if re.search(r"\bвчера(?:шн\w*)?\b", normalized):
            day = today - timedelta(days=1)
            return day, day + timedelta(days=1), f"вчера, {day:%d.%m.%Y}"

        if any(
            phrase in normalized
            for phrase in ("текущий месяц", "этот месяц", "этом месяце", "с начала месяца")
        ):
            start = today.replace(day=1)
            return start, today + timedelta(days=1), f"{start:%m.%Y}"

        if any(
            phrase in normalized
            for phrase in ("прошлый месяц", "предыдущий месяц", "прошлом месяце")
        ):
            end = today.replace(day=1)
            previous_day = end - timedelta(days=1)
            start = previous_day.replace(day=1)
            return start, end, f"{start:%m.%Y}"

        year_match = re.search(r"\b(20\d{2})\b", normalized)
        explicit_year = int(year_match.group(1)) if year_match else None
        for month_number, forms in RUSSIAN_MONTHS:
            if not any(re.search(rf"\b{re.escape(form)}\b", normalized) for form in forms):
                continue
            year = explicit_year or current.year
            if explicit_year is None and month_number > current.month:
                year -= 1
            start = datetime(year, month_number, 1, tzinfo=MOSCOW_TZ)
            if month_number == 12:
                end = datetime(year + 1, 1, 1, tzinfo=MOSCOW_TZ)
            else:
                end = datetime(year, month_number + 1, 1, tzinfo=MOSCOW_TZ)
            return start, end, f"{month_number:02d}.{year}"

        match = re.search(
            r"(?:\bза\b|\bна\b)\s*(\d{1,2})[./](\d{1,2})(?:[./](\d{2,4}))?",
            normalized,
        )
        if not match:
            return None
        day, month = int(match.group(1)), int(match.group(2))
        year_raw = match.group(3)
        year = current.year if not year_raw else int(year_raw)
        if year < 100:
            year += 2000
        try:
            start = datetime(year, month, day, tzinfo=MOSCOW_TZ)
        except ValueError:
            return None
        return start, start + timedelta(days=1), start.strftime("%d.%m.%Y")

    def owner_target_name(self, target: str) -> str:
        if target == "all":
            return "Все водители"
        if self.is_owner(int(target)):
            return "Владелец"
        user = self.ledger.get_user(int(target))
        return user.display_name if user else "Отправитель не определён"

    async def send_owner_panel(self, chat_id: int) -> None:
        await self.send_message(
            chat_id,
            "📊 Расходы\n\nЧто хотите посмотреть?",
            self.owner_panel_keyboard(),
        )

    def owner_assistant_keyboard(self) -> dict[str, Any]:
        assistants = [
            user for user in self.ledger.list_active_users() if user.role == "assistant"
        ]
        rows = [
            [
                {
                    "text": user.display_name,
                    "callback_data": f"owner:assistant:{user.telegram_user_id}",
                }
            ]
            for user in assistants
        ]
        rows.append([{"text": "⬅️ Кабинет", "callback_data": "owner:panel"}])
        return {"inline_keyboard": rows}

    async def send_owner_assistant_report(
        self, chat_id: int, assistant_id: int, period: str = "month"
    ) -> None:
        start, end, label = self.period_bounds(period)
        summary = self.ledger.assistant_summary(
            assistant_id,
            start.isoformat(timespec="seconds"),
            end.isoformat(timespec="seconds"),
        )
        name = self.owner_target_name(str(assistant_id))
        await self.send_message(
            chat_id,
            f"👩‍💼 {name}\n"
            f"Период: {label}\n\n"
            f"Начальный остаток: {format_balance(summary['opening'])}\n"
            f"Получила переводами: {format_rubles(summary['transfer'])}\n"
            f"Взяла из бухгалтерии: {format_rubles(summary['accounting'])}\n"
            f"Возвраты на карту: {format_rubles(summary['refund'])}\n"
            f"Списано по чекам до возвратов: {format_rubles(summary['spent'])}\n"
            f"В том числе {format_rubles(summary['advances'])} авансами\n"
            f"Чеков: {summary['count']}\n"
            f"Корректировка по остаткам: {format_rubles(summary['adjustment'])}\n"
            f"Остаток на конец периода: {format_balance(summary['closing'])}\n\n"
            f"Текущий остаток: {format_balance(summary['balance'])}",
            {
                "inline_keyboard": [
                    [
                        {"text": "Сегодня", "callback_data": f"owner:assistant_report:{assistant_id}:today"},
                        {"text": "7 дней", "callback_data": f"owner:assistant_report:{assistant_id}:7d"},
                    ],
                    [
                        {"text": "Месяц", "callback_data": f"owner:assistant_report:{assistant_id}:month"},
                        {"text": "30 дней", "callback_data": f"owner:assistant_report:{assistant_id}:30d"},
                    ],
                    [{"text": "🧾 Чеки", "callback_data": f"owner:driver:{assistant_id}"}],
                    [{"text": "⬅️ Кабинет", "callback_data": "owner:panel"}],
                ]
            },
        )

    @staticmethod
    def parse_amount(text: str) -> Decimal | None:
        match = re.fullmatch(
            r"(\d+(?:[ \u00a0\u202f]\d{3})*(?:[.,]\d{1,2})?)\s*(?:₽|руб\.?|р\.?)?",
            text.strip(), re.IGNORECASE,
        )
        if not match:
            return None
        amount = Decimal("".join(match[1].split()).replace(",", "."))
        try:
            kopecks(amount)
        except ValueError:
            return None
        return amount

    async def record_assistant_movement(
        self, chat_id: int, user_id: int, kind: str, amount: Decimal, event_key: str
    ) -> None:
        movement_id = self.ledger.add_cash_movement(
            telegram_user_id=user_id,
            kind=kind,
            amount=amount,
            event_key=event_key,
        )
        if movement_id is None:
            await self.send_message(chat_id, DUPLICATE_OPERATION_TEXT)
            return
        label = "Получила перевод" if kind == "transfer" else "Взяла из бухгалтерии"
        balance = self.ledger.assistant_balance(user_id)
        await self.send_message(
            chat_id,
            f"✅ Записано: {label.lower()} {format_rubles(amount)}.\n"
            f"Текущий остаток: {format_balance(balance)}",
            self.assistant_keyboard(),
        )
        owner_id = self.owner_id()
        user = self.ledger.get_user(user_id)
        if owner_id:
            await self.send_message(
                owner_id,
                f"👩‍💼 {user.display_name if user else user_id}\n"
                f"{label}: {format_rubles(amount)}\n"
                f"Операция №{movement_id}. Остаток: {format_balance(balance)}",
            )

    async def record_assistant_refund(
        self, chat_id: int, user_id: int, expense_id: int, amount: Decimal, event_key: str
    ) -> None:
        expense = self.ledger.get_expense(expense_id)
        movement_id = self.ledger.add_refund(
            telegram_user_id=user_id,
            expense_id=expense_id,
            amount=amount,
            event_key=event_key,
        )
        if movement_id is None:
            await self.send_message(chat_id, DUPLICATE_OPERATION_TEXT)
            return
        updated = self.ledger.get_expense(expense_id)
        balance = self.ledger.assistant_balance(user_id)
        remaining = updated.net_amount if updated else Decimal("0")
        await self.send_message(
            chat_id,
            f"✅ Возврат {format_rubles(amount)} записан к чеку №{expense_id}.\n"
            f"Остаток расхода по чеку: {format_rubles(remaining)}.\n"
            f"Текущий остаток на карте: {format_balance(balance)}",
            self.assistant_keyboard(),
        )
        owner_id = self.owner_id()
        user = self.ledger.get_user(user_id)
        if owner_id:
            await self.send_message(
                owner_id,
                f"↩️ Возврат на карту помощника\n"
                f"Помощник: {user.display_name if user else user_id}\n"
                f"Исходный чек: №{expense_id} · {expense.beneficiary if expense else ''}\n"
                f"Возвращено: {format_rubles(amount)}\n"
                f"Осталось расходом: {format_rubles(remaining)}\n"
                f"Операция №{movement_id}.",
            )

    async def send_owner_report(
        self,
        chat_id: int,
        target: str,
        start: datetime,
        end: datetime,
        period_label: str,
        *,
        show_receipts: bool = False,
        period_code: str | None = None,
    ) -> None:
        driver_id = None if target == "all" else int(target)
        expenses, total, count = self.ledger.report(
            start_iso=start.isoformat(timespec="seconds"),
            end_iso=end.isoformat(timespec="seconds"),
            telegram_user_id=driver_id,
            drivers_only=target == "all",
            limit=20,
        )
        driver_name = self.owner_target_name(target)
        lines = [
            f"📊 {driver_name}",
            f"Период: {period_label}",
            f"Чеков: {count}",
            f"Итого: {total:,.2f} ₽".replace(",", " "),
        ]
        if show_receipts and expenses:
            lines.append("\nПоследние чеки:")
            for expense in expenses:
                created = datetime.fromisoformat(expense.created_at).astimezone(MOSCOW_TZ)
                amount = (
                    f"{expense.net_amount:,.2f} ₽".replace(",", " ")
                    if expense.net_amount is not None
                    else "сумма не указана"
                )
                sender = self.owner_target_name(str(expense.telegram_user_id))
                sender_prefix = f"{sender} · " if target == "all" else ""
                lines.append(
                    f"#{expense.id} · {created:%d.%m %H:%M} · {sender_prefix}"
                    f"{expense.beneficiary} · {amount} · "
                    f"{expense.note or expense.merchant or 'без описания'}"
                )
        elif show_receipts:
            lines.append("\nЗа этот период подтверждённых чеков нет.")

        receipt_rows = []
        if show_receipts:
            receipt_rows.extend(
                [
                    [
                        {
                            "text": f"🧾 Открыть чек №{expense.id}",
                            "callback_data": f"owner:receipt:{expense.id}",
                        }
                    ]
                    for expense in expenses[:10]
                ]
            )
        elif count and period_code:
            receipt_rows.append(
                [
                    {
                        "text": "🧾 Чеки из отчёта",
                        "callback_data": f"owner:receipts:{target}:{period_code}",
                    }
                ]
            )
        receipt_rows.extend(
            [
                [
                    {
                        "text": "📅 Другой период",
                        "callback_data": f"owner:period:{target}",
                    }
                ],
                [{"text": "⬅️ Кабинет", "callback_data": "owner:panel"}],
            ]
        )
        await self.send_message(
            chat_id,
            "\n".join(lines),
            {"inline_keyboard": receipt_rows},
        )

    async def send_owner_receipt(self, chat_id: int, expense_id: int) -> None:
        expense = self.ledger.get_expense(expense_id)
        if not expense:
            await self.send_message(chat_id, "Чек не найден.")
            return
        created = datetime.fromisoformat(expense.created_at).astimezone(MOSCOW_TZ)
        amount = (
            f"{expense.amount:,.2f} ₽".replace(",", " ")
            if expense.amount is not None
            else "не распознана"
        )
        caption = (
            f"Чек №{expense.id} — {self.receipt_status_text(expense)}\n"
            f"Дата: {created:%d.%m.%Y %H:%M}\n"
            f"Отправитель: {self.owner_target_name(str(expense.telegram_user_id))}\n"
            f"Графа: {expense.beneficiary}\n"
            f"Сумма: {amount}\n"
            f"Магазин: {expense.merchant or 'не распознан'}\n"
            f"Категория: {expense.category or 'не определена'}"
        )
        if expense.refunded and expense.net_amount is not None:
            caption += (
                f"\nВозвращено: {expense.refunded:,.2f} ₽"
                f"\nИтого расходом: {expense.net_amount:,.2f} ₽"
            ).replace(",", " ")
        if expense.vehicle:
            caption += f"\nАвтомобиль: {expense.vehicle}"
        if expense.payment_method:
            payment_label = (
                "Безнал по договору"
                if expense.payment_method == "company_contract"
                else "Личная оплата"
            )
            caption += f"\nОплата: {payment_label}"
        if expense.note:
            caption += f"\nОписание: {expense.note}"
        items = self.ledger.receipt_items(expense.id)
        if items:
            item_lines = []
            for item in items[:12]:
                quantity = f" × {item.quantity}" if item.quantity is not None else ""
                total = f" — {item.total:,.2f} ₽".replace(",", " ") if item.total is not None else ""
                item_lines.append(f"• {item.name}{quantity}{total}")
            caption += "\n\nПозиции:\n" + "\n".join(item_lines)
            if len(items) > 12:
                caption += f"\n…ещё {len(items) - 12}"
        path = Path(expense.receipt_path) if expense.receipt_path else None
        if path and not path.is_file():
            cloud_path = self.settings.receipts_dir / path.name
            path = cloud_path if cloud_path.is_file() else path
        if path and path.is_file():
            await self.send_local_photo(chat_id, path, caption)
        else:
            await self.send_message(chat_id, caption + "\n\nФотография не сохранилась.")
        await self.send_message(
            chat_id,
            f"Что сделать с чеком №{expense.id}?",
            self.receipt_actions_keyboard(expense.id, rejected=expense.status == "rejected"),
        )

    async def send_company_mercedes_report(self, chat_id: int) -> None:
        start, end, label = self.period_bounds("month")
        expenses, total = self.ledger.company_contract_report(
            start_iso=start.isoformat(timespec="seconds"),
            end_iso=end.isoformat(timespec="seconds"),
        )
        if not expenses:
            await self.send_message(
                chat_id,
                f"За {label} безналичных чеков Mercedes нет.",
                self.owner_home_keyboard(),
            )
            return

        output = io.StringIO()
        writer = csv.writer(output, delimiter=";")
        writer.writerow(
            ["Дата", "Чек №", "Сумма", "Магазин", "Отправитель", "Автомобиль", "Описание"]
        )
        for expense in expenses:
            created = datetime.fromisoformat(expense.created_at).astimezone(MOSCOW_TZ)
            writer.writerow(
                [
                    created.strftime("%d.%m.%Y"),
                    expense.id,
                    f"{expense.net_amount or Decimal('0'):.2f}",
                    expense.merchant or "",
                    self.owner_target_name(str(expense.telegram_user_id)),
                    expense.vehicle or "",
                    expense.note or "",
                ]
            )
        content = ("\ufeff" + output.getvalue()).encode("utf-8")
        await self.send_document_bytes(
            chat_id,
            f"mercedes_beznal_{start:%Y-%m}.csv",
            content,
            (
                f"Безнал Mercedes за {label}\n"
                f"Чеков: {len(expenses)}\n"
                f"Итого: {total:,.2f} ₽"
            ).replace(",", " "),
        )
        await self.send_message(
            chat_id,
            "Файл можно переслать в бухгалтерию для сверки.",
            self.owner_home_keyboard(),
        )

    @staticmethod
    def referenced_receipt_id(message: dict[str, Any]) -> int | None:
        parts = [str(message.get("text", "")), str(message.get("caption", ""))]
        reply = message.get("reply_to_message") or {}
        parts.extend([str(reply.get("text", "")), str(reply.get("caption", ""))])
        for value in parts:
            receipt_id = TelegramBot.receipt_id_from_text(value)
            if receipt_id is not None:
                return receipt_id
        return None

    @staticmethod
    def receipt_id_from_text(text: str) -> int | None:
        normalized = text.lower().replace("ё", "е")
        if match := re.fullmatch(r"\s*(?:(?:покажи|найди|открой)\s+)?№\s*(\d+)[.?! ]*", normalized):
            return int(match[1])
        digit_patterns = (
            r"\bчек(?:а|у|е|ом)?\s*(?:№|номер)?\s*(\d+)\b",
            r"\bчек(?:а|у|е|ом)?(?:\s+[а-яa-z-]+){0,4}\s+(?:№|номер)\s*(\d+)\b",
        )
        for pattern in digit_patterns:
            if match := re.search(pattern, normalized, re.IGNORECASE):
                return int(match.group(1))

        number_words = {
            "один": 1,
            "первый": 1,
            "первого": 1,
            "два": 2,
            "второй": 2,
            "второго": 2,
            "три": 3,
            "третий": 3,
            "третьего": 3,
            "четыре": 4,
            "четвертый": 4,
            "четвертого": 4,
            "пять": 5,
            "пятый": 5,
            "пятого": 5,
            "шесть": 6,
            "шестой": 6,
            "семь": 7,
            "седьмой": 7,
            "восемь": 8,
            "восьмой": 8,
            "девять": 9,
            "девятый": 9,
            "десять": 10,
            "десятый": 10,
        }
        words = "|".join(number_words)
        word_patterns = (
            rf"\bчек(?:а|у|е|ом)?\s*(?:№|номер)?\s*({words})\b",
            rf"\bчек(?:а|у|е|ом)?(?:\s+[а-яa-z-]+){{0,4}}\s+(?:№|номер)\s*({words})\b",
        )
        for pattern in word_patterns:
            if match := re.search(pattern, normalized, re.IGNORECASE):
                return number_words[match.group(1)]
        return None

    @staticmethod
    def asks_to_show_receipt(text: str) -> bool:
        normalized = text.lower().replace("ё", "е")
        return "чек" in normalized and any(
            phrase in normalized
            for phrase in (
                "покажи",
                "показать",
                "найди",
                "найти",
                "открой",
                "пришли",
                "что за чек",
                "фото чека",
            )
        )

    @staticmethod
    def asks_about_receipt_problem(text: str) -> bool:
        normalized = text.lower().replace("ё", "е")
        return (
            "почему" in normalized
            and any(word in normalized for word in ("отклон", "не принят", "отказ"))
        ) or any(
            phrase in normalized
            for phrase in (
                "что он делает не так",
                "что не так",
                "почему не принят",
                "почему отклон",
                "почему отказ",
                "причина отказ",
            )
        )

    @staticmethod
    def should_remember_owner_text(text: str) -> bool:
        value = text.strip()
        ignored = {
            "📊 Кабинет владельца",
            "🧾 Новый чек",
            "📊 Расходы",
            "💬 Вопрос",
            "💬 Спросить бухгалтера",
            "ℹ️ Помощь",
            "Несколько детей",
            *BENEFICIARIES,
            *VEHICLES,
            *ASSISTANT_CATEGORIES,
        }
        return bool(value) and not value.startswith("/") and value not in ignored

    @staticmethod
    def owner_text_is_instruction(text: str) -> bool:
        normalized = text.lower().replace("ё", "е").strip()
        if normalized.endswith("?"):
            return False
        markers = (
            "запомни",
            "учти",
            "в дальнейшем",
            "должен",
            "должна",
            "нужно",
            "не надо",
            "неправильно",
            "правильно",
            "это все",
            "у нас",
            "если ",
            "когда ",
        )
        return len(normalized) >= 8 and any(marker in normalized for marker in markers)

    @staticmethod
    def context_has_accounting_records(context: list[dict[str, object]]) -> bool:
        return any(
            row.get("record_type") in {"expense", "cash_movement"}
            for row in context
        )

    @staticmethod
    def receipt_status_text(expense: Expense) -> str:
        if expense.status == "awaiting_ocr":
            return "ждёт распознавания. Расход не учтён."
        if expense.status == "rejected":
            reason = (expense.rejection_reason or "причина не сохранена").rstrip(". ")
            return f"отклонён. Причина: {reason}. Расход не учтён."
        if expense.status == "pending":
            missing = []
            if expense.beneficiary == "Не распределено":
                missing.append("выбрать графу расхода")
            if expense.beneficiary == "Автотранспорт" and not expense.vehicle:
                missing.append("выбрать автомобиль")
            if expense.vehicle == "Mercedes" and not expense.payment_method:
                missing.append("указать способ оплаты")
            return "ждёт уточнения: " + (", ".join(missing) or "завершить распределение") + "."
        return "принят."

    def receipt_summary(self, expense: Expense) -> str:
        sender = self.owner_target_name(str(expense.telegram_user_id))
        date = datetime.fromisoformat(expense.created_at).astimezone(MOSCOW_TZ)
        amount = format_rubles(expense.amount) if expense.amount is not None else "сумма не распознана"
        merchant = f" · {expense.merchant}" if expense.merchant else ""
        return (
            f"Чек №{expense.id} — {self.receipt_status_text(expense)}\n"
            f"{date:%d.%m.%Y %H:%M} · {sender} · {amount}{merchant}"
        )

    async def send_receipt_page(
        self, chat_id: int, rejected_only: bool, start: int, end: int, before_id: int = 0
    ) -> None:
        rows = self.ledger.receipt_page(
            rejected_only=rejected_only, before_id=before_id, start=start, end=end, limit=11
        )
        if not rows:
            await self.send_message(chat_id, "Отклонённых чеков нет." if rejected_only else "Чеков нет.")
            return
        text = "Отклонённые чеки" if rejected_only else "Все чеки"
        buttons = []
        for row in rows[:10]:
            summary = self.receipt_summary(row)
            if len(text) + len(summary) > 3900 and buttons:
                break
            text += "\n\n" + summary[:3900]
            last_id = row.id
            buttons.append({"text": f"№{row.id}", "callback_data": f"owner:receipt:{row.id}"})
        keyboard = [buttons[i:i + 4] for i in range(0, len(buttons), 4)]
        if last_id != rows[-1].id:
            keyboard.append([{
                "text": "Ещё чеки",
                "callback_data": f"owner:browse:{int(rejected_only)}:{start}:{end}:{last_id}",
            }])
        await self.send_message(chat_id, text, {"inline_keyboard": keyboard})

    @staticmethod
    def sender_question_from_text(text: str) -> str | None:
        match = re.match(
            r"^\s*спроси(?:те)?[^,:–—-]*[,:–—-]\s*(.+?)\s*$",
            text,
            re.IGNORECASE,
        )
        return match.group(1) if match else None

    async def handle_owner_finance_question(
        self,
        chat_id: int,
        question: str,
        *,
        receipt_id: int | None = None,
    ) -> None:
        if receipt_id is not None:
            expense = self.ledger.get_expense(receipt_id)
            if not expense:
                await self.send_message(chat_id, f"Чек №{receipt_id} не найден.")
                return
            if self.asks_to_show_receipt(question) or re.match(
                r"(?:покажи|найди|открой)\s+№", question, re.I
            ):
                await self.send_owner_receipt(chat_id, receipt_id)
                return
            if (
                expense.status != "confirmed"
                or self.asks_about_receipt_problem(question)
                or re.fullmatch(r"\s*(?:чек\s*)?(?:№|номер)?\s*\d+[.?! ]*", question, re.I)
                or not self.settings.openai_api_key
            ):
                keyboard = (
                    self.receipt_actions_keyboard(expense.id, rejected=True)
                    if expense.status == "rejected" else self.owner_home_keyboard()
                )
                await self.send_message(chat_id, self.receipt_summary(expense), keyboard)
                return
            if re.search(r"кто (?:прислал|отправил|отправитель)|чей чек", question, re.I):
                name = self.owner_target_name(str(expense.telegram_user_id))
                await self.send_message(chat_id, f"Чек №{receipt_id}. {name}" if name == "Отправитель не определён"
                                        else f"Чек №{receipt_id}. Отправитель — {name}.")
                return
        elif match := re.fullmatch(
            r"(?:(?:покажи|найди|пришли|список)\s+)?(?:все\s+)?(отклоненные\s+|непринятые\s+)?чеки"
            r"(?:\s+(?:за\s+)?(сегодня|вчера|позавчера|этот месяц|прошлый месяц))?[.?! ]*",
            question.lower().replace("ё", "е"),
        ):
            bounds = self.question_period_bounds(question)
            await self.send_receipt_page(
                chat_id, bool(match[1]), int(bounds[0].timestamp()) if bounds else 0,
                int(bounds[1].timestamp()) if bounds else 0,
            )
            return
        if not self.settings.openai_api_key:
            await self.send_message(chat_id, "OpenAI API пока не подключён.")
            return
        period = (
            self.question_period_bounds(question) if receipt_id is None else None
        )
        context = self.ledger.finance_question_context(
            receipt_id=receipt_id,
            start_iso=period[0].isoformat(timespec="seconds") if period else None,
            end_iso=period[1].isoformat(timespec="seconds") if period else None,
        )
        if receipt_id is not None and not any(
            row.get("record_type") == "expense" for row in context
        ):
            await self.send_message(chat_id, self.receipt_summary(expense))
            return
        if period and not self.context_has_accounting_records(context) and not (
            re.search(r"остат|баланс", question, re.IGNORECASE)
            and any(row.get("record_type") == "assistant_balance" for row in context)
        ):
            await self.send_message(
                chat_id,
                f"За {period[2]} сохранённых расходов и движений денег нет.",
                self.owner_home_keyboard(),
            )
            return
        await self.send_message(chat_id, "Считаю по сохранённым чекам…")
        try:
            answer = await answer_finance_question(
                (
                    question
                    if not period
                    else f"{question}\nТочный запрошенный период: {period[2]}."
                ),
                context=context,
                api_key=self.settings.openai_api_key,
                model=self.settings.openai_model,
            )
        except Exception as error:
            LOGGER.exception("Owner finance question failed")
            await self.send_message(
                chat_id,
                service_error(error) + " Вопрос не обработан. Формулировку менять не нужно.",
            )
            return
        chunks = [answer[start : start + 4000] for start in range(0, len(answer), 4000)]
        for index, chunk in enumerate(chunks):
            await self.send_message(
                chat_id,
                chunk,
                self.owner_home_keyboard() if index == len(chunks) - 1 else None,
            )

    async def relay_owner_question_to_sender(
        self, chat_id: int, expense_id: int, question: str
    ) -> None:
        expense = self.ledger.get_expense(expense_id)
        if not expense:
            await self.send_message(chat_id, f"Чек №{expense_id} не найден.")
            return
        sender = self.ledger.get_user(expense.telegram_user_id)
        sender_name = self.owner_target_name(str(expense.telegram_user_id))
        await self.send_message(
            expense.telegram_user_id,
            f"Владелец задаёт вопрос по чеку №{expense.id}:\n\n{question}\n\n"
            "Нажмите кнопку ниже и напишите ответ.",
            {
                "inline_keyboard": [
                    [
                        {
                            "text": "✍️ Ответить владельцу",
                            "callback_data": f"sender:reply:{expense.id}",
                        }
                    ]
                ]
            },
        )
        await self.send_message(
            chat_id,
            f"Вопрос по чеку №{expense.id} отправлен: {sender_name}.",
        )

    async def review_owner_receipt(
        self, chat_id: int, expense_id: int, action: str,
        amount: Decimal | None = None, message_id: int | None = None,
    ) -> None:
        if not self.is_owner(chat_id):
            return
        result, other = self.ledger.review_receipt(
            expense_id, chat_id, accept=action != "keep", amount=amount,
            allow_similar=action == "separate",
        )
        label = f"Чек №{expense_id}"
        if result == "similar":
            suffix = f":{kopecks(amount)}" if amount is not None else ""
            await self.send_message(
                chat_id,
                f"{label} пока не принят. У отправителя есть чек №{other} с такой же "
                "суммой в пределах суток. Это отдельный расход?",
                {"inline_keyboard": [
                    [{"text": "Да, это отдельный расход",
                      "callback_data": f"owner:separate:{expense_id}{suffix}"}],
                    [{"text": "❌ Оставить отклонённым", "callback_data": f"owner:keep:{expense_id}"}],
                ]},
            )
            return
        if result == "accepted":
            expense = self.ledger.get_expense(expense_id)
            text = f"✅ {label} принят вручную. {format_rubles(expense.amount)} · {expense.beneficiary}."
        else:
            text = {
                "kept": f"❌ {label} оставлен отклонённым. Расход не учтён.",
                "missing": f"{label} не найден.",
                "already": f"{label} уже принят. Повторного списания нет.",
                "unavailable": f"{label} не отклонён. Статус не изменён.",
                "duplicate": f"{label} не принят. Этот документ уже зарегистрирован под №{other}.",
                "amount": f"{label} без суммы. Укажите полную сумму в рублях после команды "
                          f"/accept {expense_id} и подтвердите её кнопкой.",
                "mismatch": f"{label} уже содержит другую сумму. Откройте чек заново.",
            }[result]
        await self.send_message(chat_id, text)
        if message_id and result in {"accepted", "kept", "already"}:
            try:
                await self.api("editMessageReplyMarkup", chat_id=chat_id, message_id=message_id,
                               reply_markup=self.receipt_actions_keyboard(expense_id))
            except (httpx.HTTPError, RuntimeError):
                LOGGER.warning("Could not refresh receipt buttons for %s", expense_id)

    async def handle_owner_callback(self, callback: dict[str, Any]) -> None:
        data = str(callback.get("data", ""))
        chat_id = int(callback.get("message", {}).get("chat", {}).get("id", self.owner_id()))
        await self.api("answerCallbackQuery", callback_query_id=callback["id"])
        if match := re.fullmatch(r"owner:(accept|keep|separate):([0-9]{1,18})(?::([0-9]{1,19}))?", data):
            if self.is_owner(int(callback["from"]["id"])) and self.is_owner(chat_id):
                amount = Decimal(match[3]) / 100 if match[3] else None
                await self.review_owner_receipt(
                    chat_id, int(match[2]), match[1], amount, callback["message"].get("message_id")
                )
            return
        self.ledger.clear_owner_input(int(callback["from"]["id"]))
        if match := re.fullmatch(r"owner:browse:([01]):(\d+):(\d+):(\d+)", data):
            await self.send_receipt_page(chat_id, match[1] == "1", int(match[2]), int(match[3]), int(match[4]))
            return
        if data == "owner:panel":
            await self.send_owner_panel(chat_id)
            return
        if data == "owner:company_mercedes":
            await self.send_company_mercedes_report(chat_id)
            return
        if data == "owner:ask":
            self.ledger.set_setting(f"pending_owner_question:{self.owner_id()}", "all")
            await self.send_message(
                chat_id,
                "Задайте вопрос о чеках или расходах. Например: «Сколько круассанов "
                "купили в декабре?»",
            )
            return
        if data.startswith("owner:ask_receipt:"):
            expense_id = int(data.removeprefix("owner:ask_receipt:"))
            self.ledger.set_setting(
                f"pending_owner_question:{self.owner_id()}", str(expense_id)
            )
            await self.send_message(
                chat_id,
                f"Что хотите узнать о чеке №{expense_id}? Например: «Расшифруй попунктно».",
            )
            return
        if data.startswith("owner:ask_sender:"):
            expense_id = int(data.removeprefix("owner:ask_sender:"))
            self.ledger.set_setting(
                f"pending_owner_sender_question:{self.owner_id()}", str(expense_id)
            )
            await self.send_message(
                chat_id,
                f"Напишите вопрос отправителю по чеку №{expense_id}. Например: "
                "«Почему такие траты?»",
            )
            return
        if data == "owner:drivers":
            await self.send_owner_driver_overview(chat_id)
            return
        if data == "owner:assistants":
            assistants = [
                user for user in self.ledger.list_active_users() if user.role == "assistant"
            ]
            if not assistants:
                await self.send_message(
                    chat_id,
                    "Личный помощник пока не подключён. После её запуска бота назначьте ей эту роль.",
                    self.owner_assistant_keyboard(),
                )
            else:
                await self.send_message(
                    chat_id, "Выберите помощника:", self.owner_assistant_keyboard()
                )
            return
        if data.startswith("owner:assistant_report:"):
            _, _, assistant_id, period = data.split(":", 3)
            await self.send_owner_assistant_report(chat_id, int(assistant_id), period)
            return
        if data.startswith("owner:assistant:"):
            assistant_id = int(data.removeprefix("owner:assistant:"))
            await self.send_owner_assistant_report(chat_id, assistant_id)
            return
        if data.startswith("owner:make_assistant:"):
            assistant_id = int(data.removeprefix("owner:make_assistant:"))
            if self.ledger.set_user_role(assistant_id, "assistant"):
                user = self.ledger.get_user(assistant_id)
                await self.send_message(
                    chat_id,
                    f"{user.display_name if user else assistant_id} назначена личным помощником.",
                )
                await self.send_message(
                    assistant_id,
                    "Вы подключены как личный помощник. Здесь фиксируются расходы, "
                    "полученные деньги и возвраты на карту.",
                    self.assistant_keyboard(),
                )
            return
        if data.startswith("owner:driver:"):
            target = data.removeprefix("owner:driver:")
            start, end, label = self.period_bounds("month")
            await self.send_owner_report(
                chat_id,
                target,
                start,
                end,
                label,
                period_code="month",
            )
            return
        if data.startswith("owner:period:"):
            target = data.removeprefix("owner:period:")
            await self.send_message(
                chat_id,
                f"Период для: {self.owner_target_name(target)}",
                self.period_keyboard(target),
            )
            return
        if data.startswith("owner:receipts:"):
            _, _, target, period = data.split(":", 3)
            start, end, label = self.period_bounds(period)
            await self.send_owner_report(
                chat_id,
                target,
                start,
                end,
                label,
                show_receipts=True,
                period_code=period,
            )
            return
        if data.startswith("owner:report:"):
            _, _, target, period = data.split(":", 3)
            start, end, label = self.period_bounds(period)
            await self.send_owner_report(
                chat_id,
                target,
                start,
                end,
                label,
                period_code=period,
            )
            return
        if data.startswith("owner:custom:"):
            target = data.removeprefix("owner:custom:")
            self.ledger.set_setting(f"owner_custom_target:{self.owner_id()}", target)
            await self.send_message(
                chat_id,
                "Введите начальную и конечную дату одним сообщением.\n"
                "Пример: 01.12.2026–13.12.2026",
            )
            return
        if data.startswith("owner:receipt:"):
            await self.send_owner_receipt(
                chat_id, int(data.removeprefix("owner:receipt:"))
            )

    async def handle_custom_period(
        self, chat_id: int, user_id: int, text: str, target: str
    ) -> bool:
        match = re.fullmatch(
            r"\s*(\d{1,2}\.\d{1,2}\.\d{4})\s*[–—-]\s*"
            r"(\d{1,2}\.\d{1,2}\.\d{4})\s*",
            text,
        )
        if not match:
            await self.send_message(
                chat_id,
                "Не понял даты. Напишите так: 01.12.2026–13.12.2026",
            )
            return True
        try:
            start = datetime.strptime(match.group(1), "%d.%m.%Y").replace(tzinfo=MOSCOW_TZ)
            last_day = datetime.strptime(match.group(2), "%d.%m.%Y").replace(tzinfo=MOSCOW_TZ)
        except ValueError:
            await self.send_message(chat_id, "Такой даты не существует. Проверьте числа.")
            return True
        if start > last_day:
            await self.send_message(chat_id, "Начальная дата должна быть раньше конечной.")
            return True
        self.ledger.delete_setting(f"owner_custom_target:{user_id}")
        await self.send_owner_report(
            chat_id,
            target,
            start,
            last_day + timedelta(days=1),
            f"{start:%d.%m.%Y}–{last_day:%d.%m.%Y}",
        )
        return True

    async def handle_start(self, message: dict[str, Any]) -> None:
        chat_id = int(message["chat"]["id"])
        user_id = int(message["from"]["id"])
        start_parts = str(message.get("text", "")).split(maxsplit=1)
        payload = start_parts[1].strip() if len(start_parts) > 1 else ""
        owner_id = self.owner_id()
        if owner_id is None:
            self.ledger.set_setting("owner_telegram_id", str(user_id))
            await self.send_message(
                chat_id,
                "Готово: вы назначены владельцем семейной бухгалтерии. "
                "Теперь можно сразу отправлять фотографии чеков.",
                self.owner_home_keyboard(),
            )
            LOGGER.info("Owner registered: Telegram user %s", user_id)
            return
        if owner_id == user_id:
            await self.send_message(
                chat_id,
                "Семейный бухгалтер работает. Чек можно сразу отправить через скрепку.",
                self.owner_home_keyboard(),
            )
            return
        if payload.startswith("assistant_"):
            connected = self.ledger.redeem_invite(
                payload,
                telegram_user_id=user_id,
                display_name=self.display_name(message),
            )
            if not connected:
                await self.send_message(
                    chat_id,
                    "Эта ссылка приглашения уже использована или недействительна. "
                    "Попросите владельца прислать новую.",
                )
                return
            await self.send_message(
                chat_id,
                "Вы подключены как личный помощник. Здесь фиксируются расходы, "
                "полученные деньги и возвраты на карту.",
                self.assistant_keyboard(),
            )
            await self.send_message(
                owner_id,
                f"Личный помощник подключён: {self.display_name(message)}.",
            )
            return
        existing = self.ledger.get_user(user_id)
        if existing and existing.active:
            if existing.role == "assistant":
                await self.send_message(
                    chat_id,
                    "Вы подключены как личный помощник. Фиксируйте расходы, "
                    "полученные деньги и возвраты на карту.",
                    self.assistant_keyboard(),
                )
                return
            await self.send_message(
                chat_id,
                "Вы подключены. Нажмите «Новый чек», выберите графу и отправьте фото.",
                self.selection_keyboard(),
            )
            return
        if existing and not existing.active:
            await self.send_message(chat_id, "Ваш доступ отключён владельцем.")
            return
        self.ledger.upsert_user(
            telegram_user_id=user_id,
            role="driver",
            display_name=self.display_name(message),
            beneficiary=None,
        )
        await self.send_message(
            chat_id,
            "Готово, вы подключены. Нажмите «Новый чек», выберите графу "
            "и отправьте фотографию.",
            self.selection_keyboard(),
        )
        await self.send_message(
            owner_id,
            f"Подключён водитель: {self.display_name(message)}.",
            {
                "inline_keyboard": [
                    [
                        {
                            "text": "👩‍💼 Это личный помощник",
                            "callback_data": f"owner:make_assistant:{user_id}",
                        }
                    ]
                ]
            },
        )

    async def handle_help(self, chat_id: int, user_id: int) -> None:
        if not self.is_owner(user_id):
            user = self.ledger.get_user(user_id)
            if user and user.role == "assistant":
                await self.send_message(
                    chat_id,
                    "Выберите назначение и отправьте чек или банковскую квитанцию (фото, PDF, JPG, PNG) "
                    "с коротким описанием в подписи. Учитывается полное списание с комиссией. Отдельными кнопками "
                    "фиксируются переводы, деньги из бухгалтерии и возвраты на карту.\n" + ADVANCE_HELP,
                    self.assistant_keyboard(),
                )
                return
            await self.send_message(
                chat_id,
                "Нажмите «Новый чек», выберите графу и отправьте фотографию.",
                self.selection_keyboard(),
            )
            return
        await self.send_message(
            chat_id,
            "Команды:\n"
            "/summary — итоги текущего месяца\n"
            "/drivers — список подключённых водителей\n"
            "/remove 123456789 — отключить водителя\n"
            "/expense 10890 Марик спорт Триал-Спорт — добавить расход вручную\n\n"
            "Для обычного расхода нажмите «Новый чек».",
            self.selection_keyboard(True),
        )

    async def handle_drivers(self, chat_id: int, user_id: int) -> None:
        if not self.is_owner(user_id):
            await self.send_message(chat_id, "Команда доступна только владельцу.")
            return
        users = [user for user in self.ledger.list_active_users() if user.role == "driver"]
        if not users:
            await self.send_message(chat_id, "Водители пока не подключены.")
            return
        lines = ["Подключённые водители:"]
        lines.extend(
            f"{user.display_name} · ID {user.telegram_user_id}"
            for user in users
        )
        await self.send_message(chat_id, "\n".join(lines))

    async def handle_remove(self, message: dict[str, Any]) -> None:
        chat_id = int(message["chat"]["id"])
        user_id = int(message["from"]["id"])
        if not self.is_owner(user_id):
            await self.send_message(chat_id, "Команда доступна только владельцу.")
            return
        parts = str(message.get("text", "")).split(maxsplit=1)
        if len(parts) != 2 or not parts[1].strip().isdigit():
            await self.send_message(chat_id, "Формат: /remove 123456789")
            return
        removed = self.ledger.deactivate_user(int(parts[1].strip()))
        await self.send_message(chat_id, "Водитель отключён." if removed else "Такой водитель не найден.")

    async def handle_summary(self, chat_id: int) -> None:
        rows = self.ledger.month_summary()
        if not rows:
            await self.send_message(chat_id, "В текущем месяце расходов пока нет.")
            return
        lines = ["Расходы всех участников за текущий месяц без оплаты по договору:"]
        grand_total = Decimal("0")
        for beneficiary, total, count in rows:
            grand_total += total
            lines.append(f"{beneficiary}: {total:,.2f} ₽ · {count} чек(а)")
        lines.append(f"\nИтого: {grand_total:,.2f} ₽")
        await self.send_message(chat_id, "\n".join(lines).replace(",", " "))

    async def handle_manual_expense(self, message: dict[str, Any]) -> None:
        chat_id = int(message["chat"]["id"])
        user_id = int(message["from"]["id"])
        parts = str(message.get("text", "")).split(maxsplit=4)
        if len(parts) < 3:
            await self.send_message(
                chat_id, "Формат: /expense 10890 Марик спорт Триал-Спорт"
            )
            return
        amount = self.parse_amount(parts[1])
        if amount is None:
            await self.send_message(chat_id, "Введите положительную сумму с точностью до копейки.")
            return
        beneficiary = parts[2].capitalize()
        if beneficiary not in BENEFICIARIES:
            await self.send_message(
                chat_id,
                "Получатель: Вика, Егор, Марик, Личное, Общее или Автотранспорт.",
            )
            return
        category = parts[3] if len(parts) >= 4 else None
        merchant = parts[4] if len(parts) >= 5 else None
        expense_id = self.ledger.add_expense(
            telegram_user_id=user_id,
            beneficiary=beneficiary,
            amount=amount,
            merchant=merchant,
            category=category,
            status="confirmed",
            event_key=f"message:{chat_id}:{message['message_id']}",
        )
        if expense_id is None:
            await self.send_message(chat_id, DUPLICATE_OPERATION_TEXT)
            return
        await self.send_message(
            chat_id, f"Расход №{expense_id} записан: {amount:.2f} ₽ · {beneficiary}."
        )

    def beneficiary_keyboard(self, expense_id: int) -> dict[str, Any]:
        return {
            "inline_keyboard": [
                [
                    {
                        "text": beneficiary,
                        "callback_data": f"beneficiary:{expense_id}:{beneficiary}",
                    }
                    for beneficiary in BENEFICIARIES[:3]
                ],
                [
                    {
                        "text": beneficiary,
                        "callback_data": f"beneficiary:{expense_id}:{beneficiary}",
                    }
                    for beneficiary in BENEFICIARIES[3:]
                ],
            ]
        }

    def refund_expense_keyboard(self, user_id: int) -> dict[str, Any]:
        rows = []
        for expense in self.ledger.recent_expenses(user_id):
            amount = expense.net_amount or Decimal("0")
            rows.append(
                [
                    {
                        "text": (
                            f"Чек №{expense.id} · {expense.beneficiary} · "
                            f"{amount:,.2f} ₽"
                        ).replace(",", " "),
                        "callback_data": f"refund:{expense.id}",
                    }
                ]
            )
        return {"inline_keyboard": rows}

    def allows_bank_receipts(self, user_id: int) -> bool:
        user = self.ledger.get_user(user_id)
        return self.is_owner(user_id) or bool(user and user.active and user.role != "driver")

    async def handle_photo(self, message: dict[str, Any]) -> None:
        chat_id = int(message["chat"]["id"])
        user_id = int(message["from"]["id"])
        message_id = int(message["message_id"])
        allow_bank = self.allows_bank_receipts(user_id)
        document = message.get("document")
        suffixes = {"application/pdf": ".pdf", "image/jpeg": ".jpg", "image/png": ".png"}
        if document:
            if not allow_bank:
                await self.send_message(chat_id, "Отправьте фото чека с перечнем покупок.")
                return
            if document.get("mime_type") not in suffixes or document.get("file_size", 0) > 20_000_000:
                await self.send_message(chat_id, "Пришлите чек в PDF, JPG или PNG до 20 МБ.")
                return
        photo = document or message["photo"][-1]
        notify_owner = self.send_receipt_file if document else self.send_photo
        photo_identity = {
            "chat_id": chat_id,
            "message_id": message_id,
            "telegram_user_id": user_id,
            "file_unique_id": photo.get("file_unique_id") or None,
        }
        if self.ledger.has_photo_receipt(**photo_identity):
            await self.send_message(chat_id, DUPLICATE_RECEIPT_TEXT)
            return

        file_info = await self.api("getFile", file_id=photo["file_id"])
        if not photo_identity["file_unique_id"]:
            photo_identity["file_unique_id"] = file_info.get("file_unique_id") or None
        telegram_path = str(file_info["file_path"])
        suffix = suffixes[document["mime_type"]] if document else (Path(telegram_path).suffix or ".jpg")
        download = await self.client.get(f"{self.file_url}/{telegram_path}")
        download.raise_for_status()
        if document:
            signatures = {".pdf": b"%PDF-", ".jpg": b"\xff\xd8", ".png": b"\x89PNG\r\n\x1a\n"}
            if not download.content.startswith(signatures[suffix]) or len(download.content) > 20_000_000:
                await self.send_message(chat_id, "Не удалось открыть файл. Пришлите PDF, JPG или PNG до 20 МБ.")
                return
        photo_sha256 = hashlib.sha256(download.content).hexdigest()
        if self.ledger.has_photo_receipt(**photo_identity, photo_sha256=photo_sha256):
            await self.send_message(chat_id, DUPLICATE_RECEIPT_TEXT)
            return

        driver = self.ledger.get_user(user_id)
        caption = str(message.get("caption", "")).strip()
        advance = None
        if driver and driver.role == "assistant" and re.match(r"(?i)аванс\b", caption):
            advance = parse_advance(caption)
            if not advance:
                await self.send_message(chat_id, "Проверьте даты и описание. " + ADVANCE_HELP)
                return

        self.settings.receipts_dir.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(
            dir=self.settings.receipts_dir,
            prefix=f"{chat_id}_{message_id}_",
            suffix=suffix,
            delete=False,
        ) as local_photo:
            local_path = Path(local_photo.name)

        expense_id = None
        try:
            local_path.write_bytes(download.content)
            receipt, recognition_note = await self._recognize_photo_receipt(
                local_path, allow_bank=allow_bank
            )
            amount = receipt.amount
            note = advance.note if advance else caption or None
            caption_children = self.extract_children(caption)
            pending_keys = [
                f"pending_{field}:{user_id}"
                for field in ("beneficiary", "children", "vehicle", "payment_method")
            ]
            pending_settings = {key: self.ledger.get_setting(key) for key in pending_keys}
            pending_beneficiary, pending_children_raw, pending_vehicle, pending_payment = (
                pending_settings.values()
            )
            caption_vehicle = self.extract_vehicle(caption)
            caption_payment = self.extract_payment_method(caption)

            if len(caption_children) >= 2:
                beneficiaries = caption_children
            elif pending_children_raw:
                beneficiaries = [
                    child
                    for child in pending_children_raw.split("|")
                    if child in BENEFICIARIES[:3]
                ]
            else:
                beneficiary = (
                    pending_beneficiary
                    if driver and driver.role == "assistant"
                    else self.extract_beneficiary(caption) or pending_beneficiary
                )
                if not beneficiary and caption_vehicle:
                    beneficiary = "Автотранспорт"
                if not beneficiary and self.is_owner(user_id):
                    beneficiary = "Личное"
                beneficiaries = [beneficiary or "Не распределено"]

            beneficiary_label = " + ".join(beneficiaries)
            vehicle = (
                caption_vehicle or pending_vehicle
                if beneficiary_label == "Автотранспорт"
                else None
            )
            payment_method = None
            if beneficiary_label == "Автотранспорт" and vehicle:
                payment_method = (
                    caption_payment or (pending_payment if pending_vehicle == "Mercedes" else None)
                    if vehicle == "Mercedes"
                    else "personal"
                )
            rejection_reasons: list[str] = []
            needs_beneficiary = beneficiaries == ["Не распределено"]
            needs_vehicle = beneficiary_label == "Автотранспорт" and not vehicle
            needs_payment = vehicle == "Mercedes" and not payment_method
            if needs_beneficiary and driver and driver.role == "assistant":
                rejection_reasons.append("не выбран раздел расхода")
            if not receipt.unavailable and (issue := receipt.issue()):
                rejection_reasons.append(issue)
            if driver and driver.role == "assistant" and not note:
                rejection_reasons.append("не добавлено короткое описание расхода")
            accepted = (
                not rejection_reasons
                and not needs_beneficiary
                and not needs_vehicle
                and not needs_payment
            )
            status = (
                "confirmed"
                if accepted
                else "pending"
                if (needs_beneficiary or needs_vehicle or needs_payment)
                and not rejection_reasons
                else "rejected"
            )
            if receipt.unavailable:
                status = "awaiting_ocr"
                accepted = False
                rejection_reasons = [receipt.unavailable]
            result = self.ledger.add_photo_receipt(
                **photo_identity,
                photo_sha256=photo_sha256,
                beneficiary=beneficiary_label,
                amount=amount,
                merchant=receipt.merchant,
                category=receipt.category,
                vehicle=vehicle,
                payment_method=payment_method,
                note=note,
                receipt_path=str(local_path),
                rejection_reason="; ".join(rejection_reasons) or None,
                status=status,
                items=receipt.items,
                pending_settings=pending_settings,
                reference_digest=receipt.reference_digest(),
            )
            expense_id = result.expense_id
        finally:
            if expense_id is None:
                local_path.unlink(missing_ok=True)

        if expense_id is None:
            await self.send_message(chat_id, DUPLICATE_RECEIPT_TEXT)
            return
        if status == "awaiting_ocr":
            info = f"⏳ Фото №{expense_id} сохранено. Расход не учтён."
            if not self.is_owner(user_id):
                await self.send_message(chat_id, info + " Сервис недоступен. Переснимать не нужно.")
            if owner_id := self.owner_id():
                name = self.owner_target_name(str(user_id))
                await notify_owner(owner_id, str(photo["file_id"]),
                                      f"{info}\n{name} · {beneficiary_label}\n{receipt.unavailable}\n"
                                      f"Проверить фото без списания — /check {expense_id}")
            return
        warning = POSSIBLE_DUPLICATE_TEXT if result.possible_duplicate else ""
        if advance and accepted:
            warning += f"\nАванс за {advance.period}."
        allocation_text = f"Отмечен: {beneficiary_label}"
        if vehicle:
            allocation_text += f" · {vehicle}"
        if payment_method == "company_contract":
            allocation_text += " · Безнал по договору"
        elif payment_method == "personal":
            allocation_text += " · Личная оплата"
        status_text = (
            "✅ Принято"
            if accepted
            else "🟡 Ожидает выбора графы"
            if status == "pending"
            else "❌ Не принято"
        )
        reason_text = ""
        if rejection_reasons:
            reason_text = (
                "\nПричина: " + "; ".join(rejection_reasons) + "."
                "\nИсправьте причину отказа и отправьте чек новым сообщением."
            )
        if self.is_owner(user_id):
            keyboard = (
                self.beneficiary_keyboard(expense_id)
                if status == "pending" and needs_beneficiary
                else self.vehicle_keyboard(expense_id)
                if status == "pending" and needs_vehicle
                else self.payment_method_keyboard(expense_id)
                if status == "pending" and needs_payment
                else self.receipt_actions_keyboard(expense_id, rejected=True)
                if status == "rejected"
                else self.owner_home_keyboard()
            )
            await self.send_message(
                chat_id,
                f"{status_text}. Чек №{expense_id}.{reason_text}\n"
                f"{allocation_text}.\n{recognition_note}{warning}",
                keyboard,
            )
        else:
            driver_text = (
                f"{status_text}. Чек №{expense_id}.{reason_text}\n"
                f"{'Как оплачен Mercedes?' if needs_payment else 'Какой автомобиль?' if needs_vehicle else 'Куда отнести чек?'}"
                if status == "pending"
                else f"{status_text}. Чек №{expense_id}.{reason_text}"
            )
            await self.send_message(
                chat_id,
                driver_text + (f" Сумма {format_rubles(amount)}." if accepted else "") + warning,
                self.vehicle_keyboard(expense_id)
                if status == "pending" and needs_vehicle
                else self.payment_method_keyboard(expense_id)
                if status == "pending" and needs_payment
                else self.beneficiary_keyboard(expense_id)
                if status == "pending"
                else None,
            )
            owner_id = self.owner_id()
            if owner_id:
                driver_name = driver.display_name if driver else "Отправитель не определён"
                self.ledger.set_setting("last_owner_receipt_id", str(expense_id))
                await notify_owner(
                    owner_id,
                    str(photo["file_id"]),
                    f"{status_text}. Новый чек №{expense_id}.{reason_text}\n"
                    f"{driver_name if driver_name == 'Отправитель не определён' else 'Отправитель: ' + driver_name}\n"
                    f"{allocation_text}\n{recognition_note}{warning}",
                    self.receipt_actions_keyboard(expense_id, rejected=status == "rejected"),
                )

    async def _recognize_photo_receipt(self, local_path: Path, *, allow_bank: bool = False) -> tuple[ReceiptData, str]:
        try:
            if self.settings.openai_api_key:
                receipt = await recognize_receipt(
                    local_path,
                    api_key=self.settings.openai_api_key,
                    model=self.settings.openai_model,
                    owner_instructions=self.ledger.owner_instructions(),
                    allow_bank=allow_bank,
                )
            else:
                local = await recognize_receipt_locally(local_path)
                receipt = ReceiptData(True, local.amount, local.merchant, local.category)
            if receipt.amount is not None:
                kopecks(receipt.amount)
        except Exception as error:
            if self.settings.openai_api_key:
                LOGGER.exception("Receipt recognition failed")
                reason = service_error(error)
                return ReceiptData(False, None, None, None, unavailable=reason), reason
            LOGGER.exception("Local receipt recognition failed")
            return ReceiptData(False, None, None, None), "Не удалось прочитать документ."

        if not receipt.is_receipt:
            return receipt, "На фотографии не найден чек или документ об оплате."
        amount_text = (
            f"Сумма: {receipt.amount:.2f} ₽"
            if receipt.amount is not None
            else "Сумма не распознана"
        )
        return receipt, (
            f"{amount_text}\n"
            f"Магазин: {receipt.merchant or 'не распознан'}\n"
            f"Категория: {receipt.category or 'не определена'}"
        )

    async def handle_callback(self, callback: dict[str, Any]) -> None:
        data = str(callback.get("data", ""))
        user_id = int(callback["from"]["id"])
        if data.startswith("choose:"):
            if not self.is_allowed(user_id):
                await self.api(
                    "answerCallbackQuery",
                    callback_query_id=callback["id"],
                    text="Нет доступа",
                    show_alert=True,
                )
                return
            beneficiary = data.removeprefix("choose:")
            chat_id = int(callback["message"]["chat"]["id"])
            if beneficiary == "multiple":
                await self.api(
                    "answerCallbackQuery",
                    callback_query_id=callback["id"],
                )
                await self.send_message(
                    chat_id,
                    "Каких детей отметить?",
                    self.children_keyboard(),
                )
                return
            if beneficiary not in {
                "Вика",
                "Марик",
                "Егор",
                "Автотранспорт",
                "Личное",
            }:
                await self.api(
                    "answerCallbackQuery",
                    callback_query_id=callback["id"],
                    text="Не удалось выбрать графу",
                    show_alert=True,
                )
                return
            self.ledger.delete_setting(f"pending_children:{user_id}")
            self.ledger.delete_setting(f"pending_vehicle:{user_id}")
            self.ledger.delete_setting(f"pending_payment_method:{user_id}")
            if beneficiary == "Автотранспорт":
                await self.api(
                    "answerCallbackQuery",
                    callback_query_id=callback["id"],
                    text="Выбрано: Автотранспорт",
                )
                await self.send_message(
                    chat_id,
                    "Какой автомобиль?",
                    self.vehicle_keyboard(),
                )
                return
            self.ledger.set_setting(
                f"pending_beneficiary:{user_id}", beneficiary
            )
            await self.api(
                "answerCallbackQuery",
                callback_query_id=callback["id"],
                text=f"Выбрано: {beneficiary}",
            )
            await self.send_message(
                chat_id,
                f"Выбрано: {beneficiary}. Теперь отправьте фото чека.",
                self.keyboard_for(user_id),
            )
            return
        if data.startswith("vehicle:"):
            if not self.is_allowed(user_id):
                await self.api(
                    "answerCallbackQuery",
                    callback_query_id=callback["id"],
                    text="Нет доступа",
                    show_alert=True,
                )
                return
            vehicle = data.removeprefix("vehicle:")
            if vehicle not in VEHICLES:
                await self.api(
                    "answerCallbackQuery",
                    callback_query_id=callback["id"],
                    text="Не удалось выбрать автомобиль",
                    show_alert=True,
                )
                return
            self.ledger.delete_setting(f"pending_children:{user_id}")
            self.ledger.set_setting(f"pending_beneficiary:{user_id}", "Автотранспорт")
            self.ledger.delete_setting(f"pending_payment_method:{user_id}")
            self.ledger.set_setting(f"pending_vehicle:{user_id}", vehicle)
            await self.api(
                "answerCallbackQuery",
                callback_query_id=callback["id"],
                text=f"Выбрано: {vehicle}",
            )
            if vehicle == "Mercedes":
                await self.send_message(
                    int(callback["message"]["chat"]["id"]),
                    "Как оплачена мойка Mercedes?",
                    self.payment_method_keyboard(),
                )
                return
            await self.send_message(
                int(callback["message"]["chat"]["id"]),
                f"Автотранспорт · {vehicle}. Теперь отправьте фото чека.",
                self.keyboard_for(user_id),
            )
            return
        if data.startswith("payment:"):
            if not self.is_allowed(user_id):
                await self.api(
                    "answerCallbackQuery",
                    callback_query_id=callback["id"],
                    text="Нет доступа",
                    show_alert=True,
                )
                return
            payment_method = data.removeprefix("payment:")
            if payment_method not in {"personal", "company_contract"}:
                return
            if self.ledger.get_setting(f"pending_vehicle:{user_id}") != "Mercedes":
                await self.api(
                    "answerCallbackQuery", callback_query_id=callback["id"],
                    text="Сначала выберите Mercedes.",
                )
                return
            self.ledger.set_setting(f"pending_beneficiary:{user_id}", "Автотранспорт")
            self.ledger.set_setting(
                f"pending_payment_method:{user_id}", payment_method
            )
            label = (
                "Безнал по договору"
                if payment_method == "company_contract"
                else "Личная оплата"
            )
            await self.api(
                "answerCallbackQuery",
                callback_query_id=callback["id"],
                text=f"Выбрано: {label}",
            )
            await self.send_message(
                int(callback["message"]["chat"]["id"]),
                f"Mercedes · {label}. Теперь отправьте фото чека.",
                self.keyboard_for(user_id),
            )
            return
        if data.startswith("receipt_vehicle:"):
            if not self.is_allowed(user_id):
                await self.api(
                    "answerCallbackQuery",
                    callback_query_id=callback["id"],
                    text="Нет доступа",
                    show_alert=True,
                )
                return
            _, expense_id_raw, vehicle = data.split(":", 2)
            if vehicle not in VEHICLES:
                await self.api(
                    "answerCallbackQuery",
                    callback_query_id=callback["id"],
                    text="Не удалось выбрать автомобиль",
                    show_alert=True,
                )
                return
            expense_id = int(expense_id_raw)
            expense = self.ledger.get_expense(expense_id)
            if not expense or (
                not self.is_owner(user_id) and expense.telegram_user_id != user_id
            ):
                await self.api(
                    "answerCallbackQuery",
                    callback_query_id=callback["id"],
                    text="Этот чек недоступен",
                    show_alert=True,
                )
                return
            if not self.ledger.update_vehicle(expense_id, vehicle):
                await self.api(
                    "answerCallbackQuery", callback_query_id=callback["id"],
                    text="Выбор для этого чека уже недоступен.", show_alert=True,
                )
                return
            await self.api(
                "answerCallbackQuery",
                callback_query_id=callback["id"],
                text=f"Записано: {vehicle}",
            )
            if vehicle == "Mercedes":
                await self.send_message(
                    int(callback["message"]["chat"]["id"]),
                    f"Чек №{expense_id}: как оплачена мойка Mercedes?",
                    self.payment_method_keyboard(expense_id),
                )
                return
            await self.send_message(
                int(callback["message"]["chat"]["id"]),
                f"Чек №{expense_id} записан: Автотранспорт · {vehicle}.",
            )
            owner_id = self.owner_id()
            if owner_id and owner_id != user_id:
                sender = self.ledger.get_user(user_id)
                await self.send_message(
                    owner_id,
                    f"Чек №{expense_id} распределён: Автотранспорт · {vehicle}.\n"
                    f"Отправитель: {self.owner_target_name(str(user_id))}.",
                    self.owner_home_keyboard(),
                )
            return
        if data.startswith("receipt_payment:"):
            if not self.is_allowed(user_id):
                await self.api(
                    "answerCallbackQuery",
                    callback_query_id=callback["id"],
                    text="Нет доступа",
                    show_alert=True,
                )
                return
            _, expense_id_raw, payment_method = data.split(":", 2)
            if payment_method not in {"personal", "company_contract"}:
                return
            expense_id = int(expense_id_raw)
            expense = self.ledger.get_expense(expense_id)
            if not expense or expense.vehicle != "Mercedes" or (
                not self.is_owner(user_id) and expense.telegram_user_id != user_id
            ):
                await self.api(
                    "answerCallbackQuery",
                    callback_query_id=callback["id"],
                    text="Этот чек недоступен",
                    show_alert=True,
                )
                return
            if not self.ledger.update_payment_method(expense_id, payment_method):
                await self.api(
                    "answerCallbackQuery", callback_query_id=callback["id"],
                    text="Выбор для этого чека уже недоступен.", show_alert=True,
                )
                return
            label = (
                "Безнал по договору"
                if payment_method == "company_contract"
                else "Личная оплата"
            )
            await self.api(
                "answerCallbackQuery",
                callback_query_id=callback["id"],
                text=f"Записано: {label}",
            )
            await self.send_message(
                int(callback["message"]["chat"]["id"]),
                f"✅ Принято. Чек №{expense_id}: Mercedes · {label}.",
            )
            owner_id = self.owner_id()
            if owner_id and owner_id != user_id:
                sender = self.ledger.get_user(user_id)
                extra = (
                    "\nЧек попадёт в месячную выгрузку для бухгалтерии."
                    if payment_method == "company_contract"
                    else ""
                )
                await self.send_message(
                    owner_id,
                    f"Чек №{expense_id}: Mercedes · {label}.\n"
                    f"Отправитель: {self.owner_target_name(str(user_id))}.{extra}",
                    self.owner_home_keyboard(),
                )
            return
        if data.startswith("sender:reply:"):
            expense_id = int(data.removeprefix("sender:reply:"))
            expense = self.ledger.get_expense(expense_id)
            if not expense or expense.telegram_user_id != user_id:
                await self.api(
                    "answerCallbackQuery",
                    callback_query_id=callback["id"],
                    text="Ответить может только отправитель чека",
                    show_alert=True,
                )
                return
            self.ledger.set_setting(
                f"pending_sender_answer:{user_id}", str(expense_id)
            )
            await self.api(
                "answerCallbackQuery",
                callback_query_id=callback["id"],
                text=f"Ответ для чека №{expense_id}",
            )
            await self.send_message(
                int(callback["message"]["chat"]["id"]),
                f"Напишите ответ владельцу по чеку №{expense_id} одним сообщением.",
            )
            return
        if data.startswith("owner:"):
            if not self.is_owner(user_id):
                await self.api(
                    "answerCallbackQuery",
                    callback_query_id=callback["id"],
                    text="Кабинет доступен только владельцу",
                    show_alert=True,
                )
                return
            await self.handle_owner_callback(callback)
            return
        if data.startswith("refund:"):
            user = self.ledger.get_user(user_id)
            if not user or not user.active or user.role != "assistant":
                await self.api(
                    "answerCallbackQuery",
                    callback_query_id=callback["id"],
                    text="Доступно только помощнику",
                    show_alert=True,
                )
                return
            expense_id = int(data.removeprefix("refund:"))
            expense = self.ledger.get_expense(expense_id)
            if (
                not expense or expense.telegram_user_id != user_id
                or expense.payment_method == "company_contract"
                or expense.status != "confirmed" or not expense.net_amount
            ):
                await self.api(
                    "answerCallbackQuery",
                    callback_query_id=callback["id"],
                    text="Чек не найден",
                    show_alert=True,
                )
                return
            if not self.ledger.select_finance_operation(
                f"callback:{callback['id']}", user_id, refund_id=expense_id
            ):
                await self.api("answerCallbackQuery", callback_query_id=callback["id"])
                return
            await self.api(
                "answerCallbackQuery",
                callback_query_id=callback["id"],
                text=f"Выбран чек №{expense_id}",
            )
            await self.send_message(
                int(callback["message"]["chat"]["id"]),
                f"Введите сумму, которая вернулась на карту по чеку №{expense_id}.",
            )
            return
        if data.startswith("children:"):
            if not self.is_allowed(user_id):
                await self.api(
                    "answerCallbackQuery",
                    callback_query_id=callback["id"],
                    text="Нет доступа",
                    show_alert=True,
                )
                return
            children = data.removeprefix("children:").split("|")
            if len(children) < 2 or any(
                child not in BENEFICIARIES[:3] for child in children
            ):
                await self.api(
                    "answerCallbackQuery",
                    callback_query_id=callback["id"],
                    text="Неверный выбор",
                    show_alert=True,
                )
                return
            self.ledger.delete_setting(f"pending_beneficiary:{user_id}")
            self.ledger.set_setting(
                f"pending_children:{user_id}", "|".join(children)
            )
            label = " + ".join(children)
            await self.api(
                "answerCallbackQuery",
                callback_query_id=callback["id"],
                text=f"Выбрано: {label}",
            )
            message = callback.get("message", {})
            if message:
                await self.send_message(
                    int(message["chat"]["id"]),
                    f"Выбрано: {label}. Теперь отправьте фото чека.",
                    self.keyboard_for(user_id),
                )
            return
        if not data.startswith("beneficiary:"):
            return
        _, expense_id_raw, beneficiary = data.split(":", 2)
        if not self.is_allowed(user_id):
            await self.api(
                "answerCallbackQuery",
                callback_query_id=callback["id"],
                text="Нет доступа",
                show_alert=True,
            )
            return
        if beneficiary not in BENEFICIARIES:
            await self.api(
                "answerCallbackQuery",
                callback_query_id=callback["id"],
                text="Не удалось выбрать графу",
                show_alert=True,
            )
            return
        expense_id = int(expense_id_raw)
        expense = self.ledger.get_expense(expense_id)
        if not expense or (
            not self.is_owner(user_id) and expense.telegram_user_id != user_id
        ):
            await self.api(
                "answerCallbackQuery",
                callback_query_id=callback["id"],
                text="Этот чек недоступен",
                show_alert=True,
            )
            return
        if not self.ledger.update_beneficiary(expense_id, beneficiary):
            await self.api(
                "answerCallbackQuery", callback_query_id=callback["id"],
                text="Выбор для этого чека уже недоступен.", show_alert=True,
            )
            return
        message = callback.get("message", {})
        if beneficiary == "Автотранспорт":
            await self.api(
                "answerCallbackQuery",
                callback_query_id=callback["id"],
                text="Теперь выберите автомобиль",
            )
            if message:
                await self.send_message(
                    int(message["chat"]["id"]),
                    f"Чек №{expense_id_raw}: какой автомобиль?",
                    self.vehicle_keyboard(expense_id),
                )
            return
        await self.api(
            "answerCallbackQuery",
            callback_query_id=callback["id"],
            text=f"Записано: {beneficiary}",
        )
        if message:
            await self.send_message(
                int(message["chat"]["id"]),
                f"Чек №{expense_id_raw} записан: {beneficiary}.",
            )
        owner_id = self.owner_id()
        if owner_id and owner_id != user_id:
            sender = self.ledger.get_user(user_id)
            await self.send_message(
                owner_id,
                f"Чек №{expense_id_raw} распределён: {beneficiary}.\n"
                f"Отправитель: {self.owner_target_name(str(user_id))}.",
                self.owner_home_keyboard(),
            )

    async def handle_update(self, update: dict[str, Any]) -> None:
        if callback := update.get("callback_query"):
            await self.handle_callback(callback)
            return
        message = update.get("message")
        if not message or "from" not in message:
            return
        user_id = int(message["from"]["id"])
        text = str(message.get("text", ""))
        if text.startswith("/start"):
            if self.is_owner(user_id):
                self.ledger.clear_owner_input(user_id)
            await self.handle_start(message)
            return
        if not self.is_allowed(user_id):
            await self.send_message(
                int(message["chat"]["id"]),
                f"Доступ не разрешён. Ваш Telegram ID: {user_id}",
            )
            return
        chat_id = int(message["chat"]["id"])
        user = self.ledger.get_user(user_id)
        event_key = f"message:{chat_id}:{message['message_id']}"
        if text and self.ledger.finance_event_seen(event_key):
            await self.send_message(chat_id, DUPLICATE_OPERATION_TEXT)
            return
        if self.is_owner(user_id) and (
            text.startswith("/") or text.strip() in {
                "📊 Кабинет владельца", "📊 Расходы", "💬 Вопрос", "💬 Спросить бухгалтера",
                "ℹ️ Помощь", "🧾 Новый чек",
            }
        ):
            self.ledger.clear_owner_input(user_id)
        if self.is_owner(user_id) and self.is_owner(chat_id) and text.startswith("/accept "):
            parts = text.split(maxsplit=2)
            amount = self.parse_amount(parts[2]) if len(parts) == 3 else None
            if not amount or not re.fullmatch(r"[0-9]{1,18}", parts[1]):
                await self.send_message(chat_id, "Введите /accept, номер чека и сумму в рублях через пробел.")
                return
            expense = self.ledger.get_expense(int(parts[1]))
            if not expense or expense.status != "rejected" or expense.amount:
                await self.send_message(chat_id, "Сумму можно указать только для отклонённого чека без суммы.")
                return
            await self.send_message(
                chat_id, f"Принять чек №{expense.id} на {format_rubles(amount)}?",
                {"inline_keyboard": [
                    [{"text": "✅ Принять чек вручную",
                      "callback_data": f"owner:accept:{expense.id}:{kopecks(amount)}"}],
                    [{"text": "❌ Оставить отклонённым", "callback_data": f"owner:keep:{expense.id}"}],
                ]},
            )
            return
        if self.is_owner(user_id) and self.should_remember_owner_text(text):
            self.ledger.add_owner_message(
                telegram_user_id=user_id,
                text=text,
                receipt_id=self.referenced_receipt_id(message),
                is_instruction=self.owner_text_is_instruction(text),
            )
        if self.is_owner(user_id) and (match := re.fullmatch(r"/check\s+(\d+)", text.strip())):
            expense = self.ledger.get_expense(int(match[1]))
            if not expense or not expense.receipt_path or not Path(expense.receipt_path).is_file():
                await self.send_message(chat_id, "Фото не найдено.")
                return
            receipt, summary = await self._recognize_photo_receipt(
                Path(expense.receipt_path), allow_bank=self.allows_bank_receipts(expense.telegram_user_id)
            )
            problem = receipt.unavailable or receipt.issue()
            lines = [f"Проверка №{expense.id}. Учёт не изменён.", problem or summary]
            if not problem:
                lines += [f"• {i.name} — {format_rubles(i.total)}" for i in receipt.items]
            result = "\n".join(lines)
            for start in range(0, len(result), 3900):
                await self.send_message(chat_id, result[start:start+3900])
            return
        pending_sender_answer = self.ledger.get_setting(
            f"pending_sender_answer:{user_id}"
        )
        if pending_sender_answer and text:
            self.ledger.delete_setting(f"pending_sender_answer:{user_id}")
            expense_id = int(pending_sender_answer)
            sender_name = user.display_name if user else self.display_name(message)
            owner_id = self.owner_id()
            if owner_id:
                await self.send_message(
                    owner_id,
                    f"Ответ от {sender_name} по чеку №{expense_id}:\n\n{text.strip()}",
                )
            await self.send_message(chat_id, "Ответ передан владельцу.")
            return
        if self.is_owner(user_id) and text:
            pending_sender_question = self.ledger.get_setting(
                f"pending_owner_sender_question:{user_id}"
            )
            if pending_sender_question:
                self.ledger.delete_setting(
                    f"pending_owner_sender_question:{user_id}"
                )
                await self.relay_owner_question_to_sender(
                    chat_id, int(pending_sender_question), text.strip()
                )
                return
            pending_owner_question = self.ledger.get_setting(
                f"pending_owner_question:{user_id}"
            )
            if pending_owner_question:
                self.ledger.delete_setting(f"pending_owner_question:{user_id}")
                receipt_id = (
                    int(pending_owner_question)
                    if pending_owner_question.isdigit()
                    else self.referenced_receipt_id(message)
                )
                await self.handle_owner_finance_question(
                    chat_id, text.strip(), receipt_id=receipt_id
                )
                return
        command = text.split(maxsplit=1)[0].split("@", 1)[0] if text.strip() else ""
        operation_buttons = {
            "💳 Получила перевод", "🏢 Взяла из бухгалтерии", "↩️ Возврат на карту",
            "💰 Мой остаток", "ℹ️ Помощь", *ASSISTANT_CATEGORIES,
        }
        if (
            user and user.role == "assistant" and text
            and not command.startswith("/") and text.strip() not in operation_buttons
        ):
            pending_kind = self.ledger.get_setting(f"pending_cash_kind:{user_id}")
            pending_refund = self.ledger.get_setting(f"pending_refund_expense:{user_id}")
            if pending_kind and pending_refund:
                await self.send_message(chat_id, "Выберите операцию заново перед вводом суммы.")
                return
            if pending_kind:
                amount = self.parse_amount(text)
                if amount is None:
                    await self.send_message(chat_id, "Введите сумму цифрами, например: 50000")
                else:
                    try:
                        await self.record_assistant_movement(
                            chat_id, user_id, pending_kind, amount, event_key
                        )
                    except ValueError as error:
                        await self.send_message(chat_id, f"Не удалось записать операцию: {error}")
                return
            if pending_refund:
                amount = self.parse_amount(text)
                if amount is None:
                    await self.send_message(chat_id, "Введите сумму возврата цифрами.")
                else:
                    try:
                        await self.record_assistant_refund(
                            chat_id, user_id, int(pending_refund), amount, event_key
                        )
                    except ValueError as error:
                        await self.send_message(chat_id, f"Не удалось записать возврат: {error}")
                return
        custom_target = (
            self.ledger.get_setting(f"owner_custom_target:{user_id}")
            if self.is_owner(user_id)
            else None
        )
        if custom_target and text:
            if re.match(r"\s*\d{1,2}[./-]\d", text):
                await self.handle_custom_period(chat_id, user_id, text, custom_target)
                return
            self.ledger.delete_setting(f"owner_custom_target:{user_id}")
        if command == "/help":
            await self.handle_help(chat_id, user_id)
        elif command == "/drivers":
            await self.handle_drivers(chat_id, user_id)
        elif command == "/remove":
            await self.handle_remove(message)
        elif text.startswith("/summary"):
            if self.is_owner(user_id):
                await self.handle_summary(chat_id)
            else:
                await self.send_message(chat_id, "Полная сводка доступна только владельцу.")
        elif command == "/expense":
            await self.handle_manual_expense(message)
        elif text.strip() == "📊 Кабинет владельца":
            if self.is_owner(user_id):
                await self.send_owner_panel(chat_id)
            else:
                await self.send_message(chat_id, "Кабинет доступен только владельцу.")
        elif text.strip() == "🧾 Новый чек":
            await self.send_message(
                chat_id,
                "Куда отнести чек?",
                self.new_receipt_keyboard(),
            )
        elif text.strip() == "ℹ️ Помощь":
            await self.handle_help(chat_id, user_id)
        elif text.strip() == "📊 Расходы":
            if self.is_owner(user_id):
                await self.send_owner_panel(chat_id)
        elif text.strip() == "💬 Вопрос":
            if self.is_owner(user_id):
                self.ledger.set_setting(f"pending_owner_question:{user_id}", "all")
                await self.send_message(
                    chat_id,
                    "Напишите вопрос о чеках или расходах.",
                )
        elif text.strip() == "💬 Спросить бухгалтера":
            if self.is_owner(user_id):
                self.ledger.set_setting(f"pending_owner_question:{user_id}", "all")
                await self.send_message(
                    chat_id,
                    "Задайте вопрос о чеках или расходах. Например: «Сколько "
                    "круассанов купили в декабре?»",
                )
            else:
                await self.send_message(chat_id, "Доступно только владельцу.")
        elif text.strip() == "💳 Получила перевод":
            if user and user.role == "assistant":
                if not self.ledger.select_finance_operation(
                    event_key, user_id, kind="transfer"
                ):
                    return
                await self.send_message(chat_id, "Введите сумму полученного перевода.")
        elif text.strip() == "🏢 Взяла из бухгалтерии":
            if user and user.role == "assistant":
                if not self.ledger.select_finance_operation(
                    event_key, user_id, kind="accounting"
                ):
                    return
                await self.send_message(chat_id, "Введите сумму, полученную из бухгалтерии.")
        elif text.strip() == "↩️ Возврат на карту":
            if user and user.role == "assistant":
                if not self.ledger.select_finance_operation(event_key, user_id):
                    return
                recent = self.ledger.recent_expenses(user_id)
                if recent:
                    await self.send_message(
                        chat_id,
                        "Выберите исходный чек, по которому деньги вернулись:",
                        self.refund_expense_keyboard(user_id),
                    )
                else:
                    await self.send_message(chat_id, "Подходящих чеков для возврата нет.")
        elif text.strip() == "💰 Мой остаток":
            if user and user.role == "assistant":
                balance = self.ledger.assistant_balance(user_id)
                await self.send_message(
                    chat_id,
                    f"Текущий остаток: {format_balance(balance)}",
                    self.assistant_keyboard(),
                )
        elif user and user.role == "assistant" and text.strip() in ASSISTANT_CATEGORIES:
            category_label = text.strip()
            if not self.ledger.select_finance_operation(event_key, user_id, category=category_label):
                return
            await self.send_message(
                chat_id,
                f"Выбран раздел «{category_label}». Теперь отправьте фото чека или электронную квитанцию (PDF, JPG, PNG) "
                "и добавьте короткое описание в подписи.\n" + ADVANCE_HELP,
                self.assistant_keyboard(),
            )
        elif message.get("photo") or (message.get("document") and self.allows_bank_receipts(user_id)):
            await self.handle_photo(message)
        elif text.strip().lower() == "несколько детей":
            await self.send_message(
                chat_id,
                "Выберите детей, к которым относится следующий чек:",
                self.children_keyboard(),
            )
        elif beneficiary := (
            self.extract_beneficiary(text)
            if not self.is_owner(user_id)
            or self.is_explicit_beneficiary_selection(text)
            else None
        ):
            self.ledger.delete_setting(f"pending_children:{user_id}")
            self.ledger.delete_setting(f"pending_payment_method:{user_id}")
            if beneficiary == "Автотранспорт":
                self.ledger.delete_setting(f"pending_beneficiary:{user_id}")
                self.ledger.delete_setting(f"pending_vehicle:{user_id}")
                await self.send_message(chat_id, "Какой автомобиль?", self.vehicle_keyboard())
            else:
                self.ledger.delete_setting(f"pending_vehicle:{user_id}")
                self.ledger.set_setting(f"pending_beneficiary:{user_id}", beneficiary)
                await self.send_message(
                    chat_id,
                    f"Принято: следующее фото чека будет записано — {beneficiary}.",
                    self.keyboard_for(user_id),
                )
        elif self.is_owner(user_id) and text.strip():
            # A normal owner message is a question or instruction, not a command
            # to classify the next receipt. Clear any selection left from an
            # earlier unfinished flow so it cannot affect a later photo.
            self.ledger.delete_setting(f"pending_beneficiary:{user_id}")
            self.ledger.delete_setting(f"pending_children:{user_id}")
            self.ledger.delete_setting(f"pending_vehicle:{user_id}")
            self.ledger.delete_setting(f"pending_payment_method:{user_id}")
            receipt_id = self.referenced_receipt_id(message)
            if receipt_id is None and self.asks_about_receipt_problem(text):
                recent_receipt = self.ledger.get_setting("last_owner_receipt_id")
                if recent_receipt and recent_receipt.isdigit():
                    receipt_id = int(recent_receipt)
            sender_question = self.sender_question_from_text(text)
            if receipt_id is not None and sender_question:
                await self.relay_owner_question_to_sender(
                    chat_id, receipt_id, sender_question
                )
            else:
                await self.handle_owner_finance_question(
                    chat_id,
                    text.strip(),
                    receipt_id=receipt_id,
                )
        else:
            await self.handle_help(chat_id, user_id)

    async def run(self) -> None:
        me = await self.api("getMe")
        self.username = str(me.get("username", ""))
        LOGGER.info("Bot @%s started", self.username)
        await self.api("deleteWebhook", drop_pending_updates=False)
        await self.refresh_role_menus_once()
        await self.prompt_unallocated_receipts()
        task = asyncio.create_task(self._daily_reconciliation())
        try:
            await self._poll_updates()
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def _daily_reconciliation(self) -> None:
        while True:
            try:
                await reconcile(self, datetime.now(MOSCOW_TZ))
            except Exception:
                LOGGER.exception("Could not start daily reconciliation")
            await asyncio.sleep(60)

    async def _poll_updates(self) -> None:
        while True:
            try:
                updates = await self.api(
                    "getUpdates", offset=self.offset, timeout=30, allowed_updates=["message", "callback_query"]
                )
                for update in updates:
                    self.offset = max(self.offset, int(update["update_id"]) + 1)
                    try:
                        await self.handle_update(update)
                    except Exception:
                        LOGGER.exception("Could not handle Telegram update")
            except (httpx.HTTPError, RuntimeError):
                LOGGER.exception("Telegram polling failed; retrying")
                await asyncio.sleep(5)

