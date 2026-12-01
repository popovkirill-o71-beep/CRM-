import asyncio
import datetime as dt
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock

import asyncpg

from bot.main import authorized, store_meeting_edit


async def check():
    pool = await asyncpg.create_pool(host="db", user="crm", database=os.environ["VERIFY_DB"],
                                     password=os.environ["POSTGRES_PASSWORD"])
    async with pool:
        await pool.execute("""INSERT INTO employees(telegram_id,role,active)
            VALUES (-81001,'member',TRUE),(-81002,'member',TRUE),(-81003,'member',FALSE),(-81004,'admin',TRUE)""")
        partner = await pool.fetchval("INSERT INTO partners(name,name_key,stream) VALUES('Verification','verification','test') RETURNING id")
        meeting = await pool.fetchval("""INSERT INTO meetings(title,stream,day,author_id,confidential)
            VALUES('Original','test',CURRENT_DATE,-81001,TRUE) RETURNING id""")
        state = SimpleNamespace(clear=AsyncMock())
        message = SimpleNamespace(answer=AsyncMock())

        async def edit(user, role, field, value):
            await store_meeting_edit(message, state, pool, user, role, meeting, field, value)

        await edit(-81002, "member", "title", "Forbidden")
        assert await pool.fetchval("SELECT title FROM meetings WHERE id=$1", meeting) == "Original"
        revoked = SimpleNamespace(chat=SimpleNamespace(type="private"), from_user=SimpleNamespace(id=-81003))
        assert not await authorized(revoked, pool)
        await edit(-81001, "member", "title", "Edited by author")
        await edit(-81004, "admin", "partner", partner)
        await edit(-81004, "admin", "day", dt.date(2026, 12, 1))
        await edit(-81001, "member", "next_step", "Follow up")
        await edit(-81001, "member", "due_on", dt.date(2026, 12, 5))
        row = await pool.fetchrow("SELECT title,day,partner_id,due_on FROM meetings WHERE id=$1", meeting)
        assert tuple(row) == ("Edited by author", dt.date(2026, 12, 1), partner, dt.date(2026, 12, 5))
        await edit(-81001, "member", "next_step", None)
        row = await pool.fetchrow("SELECT next_step,due_on FROM meetings WHERE id=$1", meeting)
        assert tuple(row) == (None, None)
        print("PASS: editing, authorization and deadline cleanup")


asyncio.run(check())
