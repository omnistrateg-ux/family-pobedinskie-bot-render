from __future__ import annotations

import asyncio
from pathlib import Path

from family_finance.config import load_settings
from family_finance.database import Ledger
from family_finance.openai_receipts import recognize_receipt


async def main() -> None:
    settings = load_settings()
    if not settings.openai_api_key:
        raise RuntimeError("OPENAI_API_KEY is not configured")

    ledger = Ledger(settings.database_path)
    expenses = ledger.expenses_missing_receipt_items()
    processed = 0
    skipped = 0
    failed = 0

    for expense in expenses:
        original = Path(expense.receipt_path or "")
        candidates = [original, settings.receipts_dir / original.name]
        image_path = next((path for path in candidates if path.is_file()), None)
        if image_path is None:
            skipped += 1
            print(f"Receipt {expense.id}: image not found")
            continue
        try:
            recognized = await recognize_receipt(
                image_path,
                api_key=settings.openai_api_key,
                model=settings.openai_model,
            )
        except Exception as error:
            failed += 1
            print(f"Receipt {expense.id}: failed ({type(error).__name__})")
            continue
        if not recognized.is_receipt:
            skipped += 1
            print(f"Receipt {expense.id}: image is not a receipt")
        elif recognized.items:
            ledger.replace_receipt_items(expense.id, recognized.items)
            processed += 1
            print(f"Receipt {expense.id}: saved {len(recognized.items)} item(s)")
        else:
            skipped += 1
            print(f"Receipt {expense.id}: no readable items")

    print(
        f"Done: processed={processed}, skipped={skipped}, failed={failed}, "
        f"total={len(expenses)}"
    )


if __name__ == "__main__":
    asyncio.run(main())
