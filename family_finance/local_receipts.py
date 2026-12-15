from __future__ import annotations

import asyncio
import json
import re
import sys
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path


@dataclass(frozen=True)
class LocalReceiptData:
    amount: Decimal | None
    merchant: str | None
    category: str | None
    text: str


def _money_values(text: str) -> list[Decimal]:
    # Keep the sign and every decimal place until the labelled total is selected.
    # Dropping invalid totals here would let an item price replace the total.
    values: list[Decimal] = []
    pattern = r"(?<![\d.,])([-−–—]?\s*(?:\d{1,3}(?:[ \u00a0]\d{3})+|\d+)[.,]\d+)"
    for raw in re.findall(pattern, text):
        normalized = "".join(raw.split()).replace(",", ".")
        if normalized[0] in "−–—":
            normalized = "-" + normalized[1:]
        values.append(Decimal(normalized))
    return values


def _labelled_values(lines: list[str], index: int, label: str) -> list[Decimal]:
    """Consider whole rubles only after a total label, never in arbitrary OCR text."""
    line = lines[index]
    tail = line[line.upper().index(label) + len(label):]
    for part in [tail, *lines[index + 1:index + 2]]:
        part = re.sub(r"^\s*[:=]?\s*[–—]\s+", "", part)
        match = re.fullmatch(
            r"\s*[:=]?\s*([-−–—]?)\s*(\d{1,3}(?: \d{3})+|\d+)\s*(?:₽|руб\.?|р\.?)?",
            part, re.IGNORECASE,
        )
        if match:
            value = Decimal(match[2].replace(" ", ""))
            return [-value if match[1] else value]
        values = _money_values(part)
        if values:
            return values
    return []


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
        label = next((name for name in payment_labels if name in upper), None)
        if label:
            candidates = _labelled_values(cleaned, index, label)
            if candidates:
                amount = candidates[0]
                break

    for index, line in enumerate(cleaned):
        if amount is not None:
            break
        upper = line.upper()
        match = re.search(r"\b(ИТОГ|ИТОГО|TOTAL)\b", upper)
        if match:
            candidates = _labelled_values(cleaned, index, match[0])
            if candidates:
                amount = candidates[-1]
                break

    if amount is None:
        for index, line in enumerate(cleaned):
            upper = line.upper()
            if "СУММА" in upper and "НДС" not in upper:
                candidates = _labelled_values(cleaned, index, "СУММА")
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

    # Prefer the printed debit only when the transfer and fee corroborate it.
    def field(pattern: str) -> Decimal | None:
        for index, line in enumerate(cleaned):
            match = re.match(pattern, line.upper())
            if match:
                values = _labelled_values(cleaned, index, match[0])
                if values:
                    return values[0]
        return None

    if any(line.upper().startswith("КОМИССИЯ") for line in cleaned):
        fee = field(r"КОМИССИЯ(?=[: =]|$)")
        transfer = field(r"СУММА(?: ПЕРЕВОДА)?(?=[: =]|$)")
        total = field(r"ИТОГО?(?=[: =]|$)")
        if (fee and fee > 0 and transfer and transfer > 0 and total == transfer + fee
                and amount in (transfer, total)):
            amount = total

    if amount is not None and (amount <= 0 or amount.as_tuple().exponent < -2):
        amount = None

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

