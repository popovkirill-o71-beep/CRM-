import asyncio
import datetime as dt
import os
from unittest.mock import AsyncMock

import asyncpg

from worker.reminders import MOSCOW, send_partner_inactivity


async def check():
    pool = await asyncpg.create_pool(host="db", user="crm", database=os.environ["VERIFY_DB"],
                                     password=os.environ["POSTGRES_PASSWORD"])
    async with pool:
        await pool.execute("""INSERT INTO employees(telegram_id,role,active)
            VALUES(-86001,'member',true),(-86002,'member',true),(-86003,'member',false)""")
        today = dt.date(2026, 12, 1)
        partner = await pool.fetchval("""INSERT INTO partners(name,name_key,stream,status,owner_id)
            VALUES('Verification inactivity','verification inactivity','test','Переговоры',-86001) RETURNING id""")
        await pool.execute("""INSERT INTO meetings(partner_id,title,stream,day,author_id,confidential)
            VALUES($1,'Visible','test',$2,-86001,false),($1,'Confidential','test',$3,-86002,true)""",
            partner, today - dt.timedelta(days=8), today)
        bot = AsyncMock()
        now = dt.datetime.combine(today, dt.time(10), MOSCOW)
        await send_partner_inactivity(bot, pool, now)
        await send_partner_inactivity(bot, pool, now)
        notices = [call for call in bot.send_message.await_args_list if call.args[0] == -86001]
        assert len(notices) == 1
        assert "23.11.2026" in notices[0].args[1] and "01.12.2026" not in notices[0].args[1]
        await pool.execute("UPDATE partners SET owner_id=-86003 WHERE id=$1", partner)
        await send_partner_inactivity(bot, pool, now)
        assert not any(call.args[0] == -86003 for call in bot.send_message.await_args_list)
        print("PASS: partner reminders honor ownership, confidentiality and deduplication")


asyncio.run(check())
