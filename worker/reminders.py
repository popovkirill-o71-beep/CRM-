import asyncio
import datetime as dt
import logging

from aiogram.exceptions import TelegramAPIError


MOSCOW = dt.timezone(dt.timedelta(hours=3))


async def send_due(bot, pool, now):
    if now.hour < 10:
        return
    meetings = await pool.fetch("""
        SELECT id FROM meetings
        WHERE due_on <= $1 AND reminded_at IS NULL AND deleted_at IS NULL
          AND next_step IS NOT NULL AND completed_at IS NULL
        ORDER BY due_on, id
    """, now.date())
    for meeting in meetings:
        async with pool.acquire() as conn, conn.transaction():
            row = await conn.fetchrow("""
                SELECT m.* FROM meetings m JOIN employees e ON m.author_id=e.telegram_id
                WHERE m.id=$1 AND e.active AND m.reminded_at IS NULL AND m.deleted_at IS NULL
                  AND m.completed_at IS NULL AND m.next_step IS NOT NULL AND m.due_on <= $2
                FOR UPDATE OF m SKIP LOCKED
            """, meeting["id"], now.date())
            if not row:
                continue
            try:
                await bot.send_message(row["author_id"], f"📌 {row['title']}\n{row['due_on']} · {row['next_step']}")
            except TelegramAPIError:
                logging.warning("Не удалось отправить напоминание для встречи %s", row["id"])
                continue
            await conn.execute("UPDATE meetings SET reminded_at=now() WHERE id=$1", row["id"])


async def reminders(bot, pool):
    while True:
        try:
            await send_due(bot, pool, dt.datetime.now(MOSCOW))
        except Exception:
            logging.exception("Ошибка проверки напоминаний")
        await asyncio.sleep(60)
