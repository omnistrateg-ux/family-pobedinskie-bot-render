from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv


@dataclass(frozen=True)
class Settings:
    telegram_bot_token: str
    admin_telegram_id: int | None
    openai_api_key: str | None
    openai_model: str
    database_path: Path
    receipts_dir: Path


def load_settings() -> Settings:
    load_dotenv()
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    if not token:
        raise RuntimeError("TELEGRAM_BOT_TOKEN is not configured")

    admin_raw = os.getenv("ADMIN_TELEGRAM_ID", "").strip()
    admin_id = int(admin_raw) if admin_raw else None
    database_path = Path(
        os.getenv("DATABASE_PATH", "data/family_finance.sqlite3")
    ).expanduser()
    receipts_dir = Path(os.getenv("RECEIPTS_DIR", "receipts")).expanduser()

    return Settings(
        telegram_bot_token=token,
        admin_telegram_id=admin_id,
        openai_api_key=os.getenv("OPENAI_API_KEY", "").strip() or None,
        openai_model=os.getenv("OPENAI_MODEL", "gpt-5.4-mini").strip(),
        database_path=database_path,
        receipts_dir=receipts_dir,
    )

