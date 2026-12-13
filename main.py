from __future__ import annotations

import asyncio
import logging

from family_finance.config import load_settings
from family_finance.database import Ledger
from family_finance.telegram_api import TelegramBot


async def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    # httpx logs full request URLs; Telegram embeds the bot token in the URL.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    settings = load_settings()
    ledger = Ledger(settings.database_path)
    bot = TelegramBot(settings, ledger)
    try:
        await bot.run()
    finally:
        await bot.close()


if __name__ == "__main__":
    asyncio.run(main())

