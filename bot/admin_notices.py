"""Copies operational notices only to configured, currently active administrators."""
import logging
import os

from aiogram.exceptions import TelegramAPIError

log = logging.getLogger(__name__)


async def admin_recipients(pool, primary):
    candidates = {primary}
    candidates.update(int(item.strip()) for item in os.getenv("CRM_ADMIN_NOTICE_IDS","").split(",")
                      if item.strip().isascii() and item.strip().isdigit() and len(item.strip()) <= 18)
    rows = await pool.fetch("SELECT telegram_id FROM employees WHERE active AND role='admin' AND telegram_id=ANY($1::bigint[])",
                            sorted(candidates))
    return {row["telegram_id"] for row in rows}


async def notify_admins(bot, pool, primary, text, **options):
    delivered = False
    for recipient in sorted(await admin_recipients(pool, primary)):
        try:
            await bot.send_message(recipient,text,**options)
            delivered = True
        except TelegramAPIError:
            log.warning("Could not send operational administrator notice")
    return delivered
