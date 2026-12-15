"""Advance coverage is metadata on one payment, never a second ledger entry."""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date

EXAMPLE = "Аванс 05.12.2026–06.12.2026 сиделка"
HELP = (
    f"Для аванса подпишите фото по образцу «{EXAMPLE}». "
    "Для одной смены укажите одну дату. Списание только в день записи чека."
)
_DAY = r"[0-9]{1,2}\.[0-9]{1,2}\.[0-9]{4}"
_PATTERN = re.compile(
    rf"аванс\s+({_DAY})(?:\s*[-–—]\s*({_DAY}))?\s+(.+)", re.I | re.S
)


@dataclass(frozen=True)
class Advance:
    start: date
    end: date
    description: str

    @property
    def period(self) -> str:
        first = f"{self.start:%d.%m.}{self.start.year:04d}"
        return first if self.start == self.end else f"{first}–{self.end:%d.%m.}{self.end.year:04d}"

    @property
    def note(self) -> str:
        return f"Аванс {self.period} {self.description}"


def _date(value: str) -> date:
    day, month, year = map(int, value.split("."))
    return date(year, month, day)


def parse_advance(note: str | None) -> Advance | None:
    match = _PATTERN.fullmatch((note or "").strip())
    if not match:
        return None
    description = match[3].strip()
    if not description or re.match(r"[-–—]|(?:(?:по|до)\s+)?[0-9]{1,2}\.[0-9]{1,2}\.", description, re.I):
        return None
    try:
        start = _date(match[1])
        end = _date(match[2]) if match[2] else start
    except ValueError:
        return None
    return Advance(start, end, description) if start <= end else None
