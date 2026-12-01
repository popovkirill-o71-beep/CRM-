import asyncio
import datetime as dt
import os

import asyncpg

from bot.main import change_feedback_status, change_followup, today
from worker.reminders import send_due
from unittest.mock import AsyncMock


async def check():
    pool = await asyncpg.create_pool(host="db", user="crm", database=os.environ["VERIFY_DB"],
                                     password=os.environ["POSTGRES_PASSWORD"])
    async with pool:
        await pool.execute("""INSERT INTO employees(telegram_id,role,active)
            VALUES (-82001,'member',TRUE),(-82002,'member',TRUE),(-82003,'admin',TRUE)""")
        meeting = await pool.fetchval("""INSERT INTO meetings(title,stream,day,author_id,next_step,due_on)
            VALUES ('Verification','test',CURRENT_DATE,-82001,'Call partner',$1) RETURNING id""", today())
        assert await change_followup(pool, meeting, -82002) is None
        row = await change_followup(pool, meeting, -82001, 3, today())
        assert row["due_on"] == today() + dt.timedelta(days=3)
        assert await change_followup(pool, meeting, -82001, 3, today()) is None
        assert await change_followup(pool, meeting, -82001) is not None
        assert await change_followup(pool, meeting, -82001) is None
        await pool.execute("UPDATE meetings SET due_on=$1 WHERE id=$2", today(), meeting)
        bot = AsyncMock()
        await send_due(bot, pool, dt.datetime.combine(today(), dt.time(11)))
        assert all(call.args[0] != -82001 for call in bot.send_message.await_args_list)
        feedback = await pool.fetchval("""INSERT INTO product_feedback(author_id,telegram_message_id,kind,description)
            VALUES (-82001,1,'idea','Verification idea') RETURNING id""")
        assert await change_feedback_status(pool, feedback, "working", -82003) is None
        assert await change_feedback_status(pool, feedback, "approved", -82002) is None
        for status in ("approved", "working", "done"):
            assert await change_feedback_status(pool, feedback, status, -82003) is not None
        assert await pool.fetchval("SELECT decided_by FROM product_feedback WHERE id=$1", feedback) == -82003
        print("PASS: step ownership, stale delay, completed reminders and admin approval gate")


asyncio.run(check())
