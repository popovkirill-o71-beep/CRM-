import asyncio
import datetime as dt
import logging

from aiogram.exceptions import TelegramAPIError
from bot.admin_notices import notify_admins


MOSCOW = dt.timezone(dt.timedelta(hours=3))


async def send_due(bot, pool, now):
    if now.hour < 9:
        return
    meetings = await pool.fetch("""
        SELECT id FROM meetings
        WHERE COALESCE(waiting_until,due_on) <= $1 AND reminded_at IS NULL AND deleted_at IS NULL
          AND next_step IS NOT NULL AND completed_at IS NULL
        ORDER BY due_on, id
    """, now.date())
    for meeting in meetings:
        async with pool.acquire() as conn, conn.transaction():
            row = await conn.fetchrow("""
                SELECT m.* FROM meetings m JOIN employees e ON m.author_id=e.telegram_id
                WHERE m.id=$1 AND e.active AND m.reminded_at IS NULL AND m.deleted_at IS NULL
                  AND m.completed_at IS NULL AND m.next_step IS NOT NULL AND COALESCE(m.waiting_until,m.due_on) <= $2
                FOR UPDATE OF m SKIP LOCKED
            """, meeting["id"], now.date())
            if not row:
                continue
            try:
                when = row["waiting_until"] or row["due_on"]
                prefix = "Пора проверить ответ партнёра" if row["waiting_until"] else "Срок следующего шага"
                await bot.send_message(row["author_id"], f"📌 {prefix}: {row['title']}\n{when} · {row['next_step']}")
            except TelegramAPIError:
                logging.warning("Не удалось отправить напоминание для встречи %s", row["id"])
                continue
            await conn.execute("UPDATE meetings SET reminded_at=now() WHERE id=$1", row["id"])


async def weekly_report(pool, start, end):
    return format_weekly_report(
        start,
        end,
        await pool.fetch("""
            SELECT stream,count(*) AS total FROM meetings
            WHERE day BETWEEN $1 AND $2 AND deleted_at IS NULL
            GROUP BY stream ORDER BY count(*) DESC,stream
        """, start, end),
        await pool.fetchval("""
            SELECT count(*) FROM meetings
            WHERE due_on < $1 AND next_step IS NOT NULL AND completed_at IS NULL AND deleted_at IS NULL
        """, end),
        await pool.fetchval("""
            SELECT count(*) FROM partners
            WHERE (created_at AT TIME ZONE 'Europe/Moscow')::date BETWEEN $1 AND $2
        """, start, end),
        await pool.fetch("""
            SELECT p.name,p.status,max(m.day) AS last_contact FROM partners p
            JOIN meetings m ON m.partner_id=p.id AND m.deleted_at IS NULL AND m.day <= $1
            WHERE p.status IN ('Переговоры','Активный партнёр','Пауза')
            GROUP BY p.id
            HAVING max(m.day) <= $1::date - CASE p.status
                WHEN 'Переговоры' THEN 7 WHEN 'Пауза' THEN 90 ELSE 30 END
            ORDER BY max(m.day),p.id LIMIT 10
        """, end),
    )


def format_weekly_report(start, end, streams, overdue, new_partners, inactive):
    count = sum(row["total"] for row in streams)
    lines = [f"📊 Сводка CRM · {start:%d.%m}–{end:%d.%m.%Y}", "", f"Встреч: {count}"]
    lines.extend(f"• {row['stream']}: {row['total']}" for row in streams)
    lines.extend((f"Новых партнёров: {new_partners}", f"Просроченных шагов: {overdue}"))
    if inactive:
        lines.extend(("", "Давно не было встреч"))
        lines.extend(f"• {row['name'][:80]} · {row['status']} · {row['last_contact']:%d.%m.%Y}" for row in inactive)
    return "\n".join(lines)[:3500]


async def send_weekly_report(bot, pool, admin, now):
    if now.weekday() < 4 or (now.weekday() == 4 and now.hour < 9):
        return
    start = now.date() - dt.timedelta(days=now.weekday())
    friday = start + dt.timedelta(days=4)
    async with pool.acquire() as conn, conn.transaction():
        inserted = await conn.fetchval("""
            INSERT INTO weekly_reports(week_start) VALUES ($1)
            ON CONFLICT DO NOTHING RETURNING week_start
        """, start)
        if inserted:
            if not await notify_admins(bot, conn, admin, await weekly_report(conn, start, friday)):
                await conn.execute("DELETE FROM weekly_reports WHERE week_start=$1", start)


async def send_partner_inactivity(bot, pool, now):
    if now.hour < 9:
        return
    rows = await pool.fetch("""
        WITH candidates AS (
            SELECT p.id,p.owner_id,p.name,p.status,max(m.day) AS last_contact
            FROM partners p
            JOIN employees e ON e.telegram_id=p.owner_id AND e.active
            JOIN meetings m ON m.partner_id=p.id AND m.deleted_at IS NULL
              AND m.day <= $1 AND (NOT m.confidential OR m.author_id=p.owner_id OR e.role='admin')
            WHERE p.status IN ('Переговоры','Активный партнёр','Пауза')
            GROUP BY p.id
        )
        SELECT p.* FROM candidates p
        WHERE p.last_contact <= $1::date - CASE p.status
            WHEN 'Переговоры' THEN 7 WHEN 'Пауза' THEN 90 ELSE 30 END
          AND NOT EXISTS (
              SELECT 1 FROM partner_inactivity_notices n
              WHERE n.partner_id=p.id AND n.owner_id=p.owner_id AND n.status=p.status
                AND n.last_contact=p.last_contact
          )
        ORDER BY p.last_contact,p.id
    """, now.date())
    for row in rows:
        try:
            async with pool.acquire() as conn, conn.transaction():
                inserted = await conn.fetchval("""
                    INSERT INTO partner_inactivity_notices(partner_id,owner_id,status,last_contact)
                    SELECT p.id,p.owner_id,p.status,$4
                    FROM partners p JOIN employees e ON e.telegram_id=p.owner_id AND e.active
                    WHERE p.id=$1 AND p.owner_id=$2 AND p.status=$3
                      AND NOT EXISTS (
                           SELECT 1 FROM meetings m WHERE m.partner_id=$1 AND m.deleted_at IS NULL
                             AND m.day>$4 AND m.day <= $5
                             AND (NOT m.confidential OR m.author_id=p.owner_id OR e.role='admin')
                      )
                    ON CONFLICT DO NOTHING RETURNING partner_id
                """, row["id"], row["owner_id"], row["status"], row["last_contact"], now.date())
                if inserted:
                    await bot.send_message(row["owner_id"], f"📌 {row['name']} · {row['status']}\n"
                                           f"Последняя доступная встреча: {row['last_contact']:%d.%m.%Y}. "
                                           "Проверьте, стоит ли связаться с партнёром.")
        except TelegramAPIError:
            logging.warning("Не удалось напомнить о партнёре %s", row["id"])


async def reminders(bot, pool, admin):
    inactivity_checked = None
    while True:
        try:
            await send_due(bot, pool, dt.datetime.now(MOSCOW))
        except Exception:
            logging.exception("Ошибка проверки напоминаний")
        try:
            await send_weekly_report(bot, pool, admin, dt.datetime.now(MOSCOW))
        except Exception:
            logging.exception("Ошибка отправки недельной сводки")
        try:
            now = dt.datetime.now(MOSCOW)
            if now.hour >= 9 and inactivity_checked != now.date():
                await send_partner_inactivity(bot, pool, now)
                inactivity_checked = now.date()
        except Exception:
            logging.exception("Ошибка проверки партнёров без контакта")
        await asyncio.sleep(60)
