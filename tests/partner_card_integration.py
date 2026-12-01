import asyncio
import datetime as dt
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock

import asyncpg

from bot.main import show_partner_card


async def check():
    pool = await asyncpg.create_pool(host="db", user="crm", database=os.environ["VERIFY_DB"],
                                     password=os.environ["POSTGRES_PASSWORD"])
    async with pool:
        partner = await pool.fetchrow("""INSERT INTO partners(name,name_key,stream)
            VALUES('Card verification','card verification','Test') RETURNING id,name,stream,status""")
        for title, day, author, confidential, step, due in (
            ("Visible meeting", 1, 81001, False, "Visible step", 10),
            ("Private meeting", 2, 81002, True, "Private step", 9),
        ):
            await pool.execute("""INSERT INTO meetings(partner_id,title,stream,day,author_id,confidential,next_step,due_on)
                VALUES($1,$2,'Test',$3,$4,$5,$6,$7)""", partner["id"], title, dt.date(2026,12,day),
                author, confidential, step, dt.date(2026,12,due))
        message = SimpleNamespace(text=None, answer=AsyncMock())
        await show_partner_card(message, pool, partner, 81001, "member")
        caption = message.answer.call_args.args[0]
        assert "Visible step" in caption and "Private step" not in caption
        assert "01.12.2026" in caption and "02.12.2026" not in caption
        await show_partner_card(message, pool, partner, 81002, "member")
        caption = message.answer.call_args.args[0]
        assert "Private step" in caption and "02.12.2026" in caption
        await show_partner_card(message, pool, partner, 81003, "admin")
        assert "Private step" in message.answer.call_args.args[0]
        print("PASS: partner card shows only the meetings and steps visible to its reader")


asyncio.run(check())
