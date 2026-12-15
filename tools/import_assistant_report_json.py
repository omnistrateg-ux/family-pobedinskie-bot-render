from __future__ import annotations

import hashlib
import json
import sys
from collections import defaultdict
from decimal import Decimal

from family_finance.config import load_settings
from family_finance.database import Ledger
from family_finance.money import kopecks


def canonical_amount(value: object) -> str:
    return format(Decimal(kopecks(value, positive=False)) / 100, ".2f")


def source_key(
    source_name: str,
    assistant_id: int,
    record_type: str,
    record: dict[str, object],
    occurrence: int,
    *,
    legacy: bool = False,
) -> str:
    canonical = json.dumps(
        {
            "source": source_name,
            "assistant_id": assistant_id,
            "record_type": record_type,
            "date": record["date"],
            "kind": record.get("kind"),
            "beneficiary": record.get("beneficiary"),
            "amount": str(record["amount"]) if legacy else canonical_amount(record["amount"]),
            "note": record.get("note") if legacy else str(record.get("note") or "") or None,
            "occurrence": occurrence,
        },
        ensure_ascii=False,
        sort_keys=True,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def main() -> None:
    payload = json.load(sys.stdin, parse_float=Decimal)
    assistant_id = int(payload["assistant_id"])
    source_name = str(payload["source_name"])
    # Validate the entire input before committing even the first row.
    for section in ("incomes", "expenses"):
        for record in payload.get(section, []):
            try:
                if section == "incomes":
                    Ledger.movement_kopecks(record["kind"], record["amount"])
                else:
                    kopecks(record["amount"])
                Ledger.normalize_import_date(record["date"])
                int(record["source_row"])
                record["kind" if section == "incomes" else "beneficiary"]
            except (KeyError, TypeError, ValueError) as error:
                raise ValueError(f"{section}, строка {record.get('source_row')}: {error}") from error
    ledger = Ledger(load_settings().database_path)
    user = ledger.get_user(assistant_id)
    if not user or user.role != "assistant" or not user.active:
        raise RuntimeError("The report owner is not an active assistant")

    occurrences: defaultdict[str, int] = defaultdict(int)
    imported_income = 0
    imported_expenses = 0
    skipped = 0

    for record_type, records in (
        ("cash_movement", payload.get("incomes", [])),
        ("expense", payload.get("expenses", [])),
    ):
        for record in records:
            fingerprint = json.dumps(
                {
                    "type": record_type,
                    "date": Ledger.normalize_import_date(record["date"]),
                    "kind": record.get("kind"),
                    "beneficiary": record.get("beneficiary"),
                    "amount": canonical_amount(record["amount"]),
                    "note": str(record.get("note") or "") or None,
                },
                ensure_ascii=False,
                sort_keys=True,
            )
            occurrence = occurrences[fingerprint]
            occurrences[fingerprint] += 1
            key = source_key(
                source_name,
                assistant_id,
                record_type,
                record,
                occurrence,
            )
            # The older schema only retained this dimension in the source hash.
            extra = record.get("beneficiary" if record_type == "cash_movement" else "kind")
            extra_identity = json.dumps(extra, ensure_ascii=False) if extra is not None else None
            legacy_keys = set()
            if extra is not None:
                fixed = canonical_amount(record["amount"])
                forms = {str(record["amount"]), fixed, fixed.rstrip("0").rstrip(".")}
                if fixed.endswith("0"):
                    forms.add(fixed[:-1])
                for amount in forms:
                    for note in ([record["note"]] if record.get("note") else [None, ""]):
                        legacy_keys.add(source_key(
                            source_name, assistant_id, record_type,
                            dict(record, amount=amount, note=note), occurrence, legacy=True,
                        ))
            if record_type == "cash_movement":
                record_id = ledger.import_cash_movement(
                    source_key=key,
                    occurrence=occurrence,
                    extra_identity=extra_identity,
                    legacy_keys=tuple(legacy_keys),
                    source_name=source_name,
                    source_row=int(record["source_row"]),
                    created_at=str(record["date"]),
                    telegram_user_id=assistant_id,
                    kind=str(record["kind"]),
                    amount=Decimal(str(record["amount"])),
                    note=str(record.get("note") or "") or None,
                )
                imported_income += int(record_id is not None)
            else:
                record_id = ledger.import_expense(
                    source_key=key,
                    occurrence=occurrence,
                    extra_identity=extra_identity,
                    legacy_keys=tuple(legacy_keys),
                    source_name=source_name,
                    source_row=int(record["source_row"]),
                    created_at=str(record["date"]),
                    telegram_user_id=assistant_id,
                    beneficiary=str(record["beneficiary"]),
                    amount=Decimal(str(record["amount"])),
                    note=str(record.get("note") or "") or None,
                )
                imported_expenses += int(record_id is not None)
            skipped += int(record_id is None)

    print(
        json.dumps(
            {
                "assistant": user.display_name,
                "imported_income": imported_income,
                "imported_expenses": imported_expenses,
                "skipped_existing": skipped,
                "balance": str(ledger.assistant_balance(assistant_id)),
            },
            ensure_ascii=False,
        )
    )


if __name__ == "__main__":
    main()
