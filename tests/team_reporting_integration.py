import asyncio
import datetime as dt
import io
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock

import asyncpg
from openpyxl import Workbook

from bot.main import export_meetings, today
from bot.partner_import import apply_import, merge_partners, prepare_import, table_rows
from bot.reporting import format_export
from worker.reminders import MOSCOW, send_weekly_report, weekly_report


async def check():
    pool = await asyncpg.create_pool(host="db", user="crm", database=os.environ["VERIFY_DB"],
                                     password=os.environ["POSTGRES_PASSWORD"])
    async with pool:
        await pool.execute("""INSERT INTO employees(telegram_id,role,stream)
            VALUES (-85001,'admin',NULL),(-85002,'lead','Маркетинг'),(-85003,'member','Маркетинг')""")
        book = Workbook()
        for row in (("Название", "Направление"), ("Verification alpha", "Маркетинг"),
                    ("Verification beta", "Маркетинг"), ("Verification beta", "Маркетинг")):
            book.active.append(row)
        buffer = io.BytesIO()
        book.save(buffer)
        rows = table_rows("example.xlsx", buffer.getvalue())
        ready, skipped = prepare_import(rows, (), ("Маркетинг",), ("Лид",))
        assert len(ready) == 2 and len(skipped) == 1
        assert await apply_import(pool, ready) == 2
        assert await apply_import(pool, ready) == 0
        source, target = [r["id"] for r in await pool.fetch(
            "SELECT id FROM partners WHERE name LIKE 'Verification %' ORDER BY name")]
        day = today()
        meeting = await pool.fetchval("""INSERT INTO meetings(partner_id,title,stream,day,author_id,summary)
            VALUES($1,'QA export','Маркетинг',$2,-85002,'Contact sample@example.org and +7 (900) 000-12-34') RETURNING id""", source, day)
        await pool.execute("INSERT INTO meeting_participants VALUES($1,-85003)", meeting)
        await pool.execute("INSERT INTO attachments(meeting_id,filename,content) VALUES($1,'test.txt',$2)", meeting, b"original")
        await pool.execute("INSERT INTO notes(partner_id,author_id,body) VALUES($1,-85002,'note')", source)
        await pool.execute("""INSERT INTO meetings(partner_id,title,stream,day,author_id,summary,confidential)
            VALUES($1,'QA private','Маркетинг',$2,-85002,'private marker',true)""", target, day)
        await pool.execute("""INSERT INTO meetings(partner_id,title,stream,day,author_id,summary)
            VALUES($1,'QA other','Инфопартнёры',$2,-85002,'other stream marker')""", target, day)
        assert await merge_partners(pool, -85002, source, target) == "denied"
        assert await merge_partners(pool, -85001, source, target) == "merged"
        assert await pool.fetchval("SELECT partner_id FROM meetings WHERE id=$1", meeting) == target
        assert await pool.fetchval("SELECT count(*) FROM notes WHERE partner_id=$1 AND body='note'", target) == 1
        assert await pool.fetchval("SELECT count(*) FROM meeting_participants WHERE meeting_id=$1", meeting) == 1
        assert await pool.fetchval("SELECT content FROM attachments WHERE meeting_id=$1", meeting) == b"original"
        assert await pool.fetchval("SELECT partner_id FROM partner_aliases WHERE alias_key='verification alpha'") == target

        message = SimpleNamespace(chat=SimpleNamespace(type="private"), answer_document=AsyncMock())
        query = SimpleNamespace(data="export_make:0:7", from_user=SimpleNamespace(id=-85002),
                                message=message, answer=AsyncMock())
        await export_meetings(query, pool)
        document = message.answer_document.call_args.args[0].data.decode()
        assert "QA export" in document and f"{day:%d.%m.%Y}" in document
        for sensitive in ("sample@example.org", "000-12-34", "private marker", "other stream marker"):
            assert sensitive not in document
        report = await weekly_report(pool, day, day)
        assert "Маркетинг" in report
        friday = day - dt.timedelta(days=day.weekday()) + dt.timedelta(days=4)
        schedule = dt.datetime.combine(friday, dt.time(18), MOSCOW)
        await pool.execute("DELETE FROM weekly_reports WHERE week_start=$1", friday - dt.timedelta(days=4))
        bot = AsyncMock()
        await send_weekly_report(bot, pool, -85001, schedule)
        await send_weekly_report(bot, pool, -85001, schedule)
        assert bot.send_message.await_count == 1
        print("PASS: import, merge, participants, export access and weekly-report deduplication")


asyncio.run(check())
