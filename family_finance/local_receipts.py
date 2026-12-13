from __future__ import annotations

import asyncio
import json
import re
import sys
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path


@dataclass(frozen=True)
class LocalReceiptData:
    amount: Decimal | None
    merchant: str | None
    category: str | None
    text: str


def _money_values(text: str) -> list[Decimal]:
    values: list[Decimal] = []
    for raw in re.findall(r"(?<!\d)(\d[\d \u00a0]{0,12}[.,]\d{1,2})(?!\d)", text):
        normalized = raw.replace(" ", "").replace(",", ".")
        try:
            values.append(Decimal(normalized))
        except InvalidOperation:
            continue
    return values


def parse_receipt_lines(lines: list[str]) -> LocalReceiptData:
    cleaned = [" ".join(line.split()) for line in lines if line.strip()]
    amount: Decimal | None = None

    # Bank-terminal slips can be photographed on top of a work order. In that
    # case the document contains many attractive but incorrect candidates such
    # as a repeated hourly rate or a subtotal for labour. Payment labels are the
    # strongest evidence and must win over generic "ИТОГ" rows elsewhere.
    payment_labels = (
        "СУММА ПЕРЕВОДА",
        "ВНЕСЕНО/АВТОРИЗОВАНО",
        "ВНЕСЕНО / АВТОРИЗОВАНО",
        "ИТОГО К ОПЛАТЕ",
        "К ОПЛАТЕ",
    )
    for index, line in enumerate(cleaned):
        upper = line.upper()
        if any(label in upper for label in payment_labels):
            candidates = _money_values(" ".join(cleaned[index : index + 2]))
            if candidates:
                amount = candidates[0]
                break

    for index, line in enumerate(cleaned):
        if amount is not None:
            break
        upper = line.upper()
        if re.search(r"\b(ИТОГ|ИТОГО|TOTAL)\b", upper):
            candidates = _money_values(line)
            if candidates:
                amount = candidates[-1]
                break
            candidates = _money_values(cleaned[index + 1]) if index + 1 < len(cleaned) else []
            if candidates:
                amount = candidates[0]
                break

    if amount is None:
        for index, line in enumerate(cleaned):
            upper = line.upper()
            if "СУММА" in upper and "НДС" not in upper:
                candidates = _money_values(" ".join(cleaned[index : index + 2]))
                if candidates:
                    amount = candidates[0]
                    break

    if amount is None:
        # Perspective photos may make Vision return columns out of reading order.
        # The total is normally the largest monetary value unless a clearly labelled
        # payment/received amount was already found by the rules above.
        all_values = _money_values("\n".join(cleaned))
        plausible = [value for value in all_values if Decimal("0") < value < Decimal("10000000")]
        if plausible:
            amount = max(plausible)

    merchant: str | None = None
    joined = "\n".join(cleaned)
    for line in cleaned[:12]:
        normalized = line.strip(" *•—-\t")
        if re.search(
            r"\b(ПЕРЕКР[ЕЁ]СТОК|ПЯТ[ЕЁ]РОЧКА|МАГНИТ|ВКУСВИЛЛ|ЛЕНТА|АШАН)\b",
            normalized,
            flags=re.IGNORECASE,
        ):
            merchant = normalized.title()
            break
    quoted = re.findall(r"[\"«]([^\"»]{2,60})[\"»]", joined)
    if not merchant and quoted:
        merchant = quoted[0].strip().title()
    if not merchant:
        for line in cleaned[:12]:
            match = re.search(
                r"\b(?:РЕСТОРАН|КАФЕ|МАГАЗИН|АПТЕКА)\s+[\"«]?(.{2,50}?)[\"»]?$",
                line,
                flags=re.IGNORECASE,
            )
            if match and "ДОБРО ПОЖАЛОВАТЬ" not in line.upper():
                merchant = match.group(1).strip()
                break

    lower = joined.lower()
    category = "другое"
    category_keywords = {
        "автотранспорт": (
            "автомоб",
            "автосервис",
            "тормоз",
            "двигател",
            "кузов",
            "инфинити",
            "infiniti",
        ),
        "питание": ("ресторан", "кафе", "продукт", "блюдо", "бутерброд", "вино"),
        "спорт": ("спорт", "фитнес", "трениров"),
        "одежда": ("одежд", "обув", "курт", "брюк"),
        "транспорт": ("такси", "бензин", "топливо", "парков"),
        "здоровье": ("аптек", "лекар", "клиник"),
        "образование": ("школ", "учеб", "книг", "курс"),
    }
    for name, keywords in category_keywords.items():
        if any(keyword in lower for keyword in keywords):
            category = name
            break

    return LocalReceiptData(
        amount=amount,
        merchant=merchant,
        category=category,
        text=joined,
    )


async def recognize_receipt_locally(image_path: Path) -> LocalReceiptData:
    binary = Path(sys.prefix) / "bin" / "receipt_ocr"
    if not binary.exists():
        raise RuntimeError(f"Local OCR helper is not built: {binary}")
    process = await asyncio.create_subprocess_exec(
        str(binary),
        str(image_path),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=60)
    if process.returncode != 0:
        raise RuntimeError(stderr.decode("utf-8", errors="replace").strip())
    lines = json.loads(stdout.decode("utf-8"))
    return parse_receipt_lines([str(line) for line in lines])

