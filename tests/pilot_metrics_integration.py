import asyncio
import datetime as dt
import os

import asyncpg

from bot.main import pilot_metrics


async def check():
    pool = await asyncpg.create_pool(host="db", user="crm", database=os.environ["VERIFY_DB"],
                                     password=os.environ["POSTGRES_PASSWORD"])
    async with pool:
        day = dt.date(2031, 4, 3)
        for offset, deleted in ((0, False), (1, False), (2, False), (None, False), (0, True)):
            saved = None if offset is None else dt.datetime.combine(
                day + dt.timedelta(days=offset), dt.time(22), dt.timezone(dt.timedelta(hours=3)))
            await pool.execute("""
                INSERT INTO meetings(title,stream,day,author_id,created_at,deleted_at)
                VALUES ('Metrics verification','Pilot test',$1,-87001,$2,CASE WHEN $3 THEN now() END)
            """, day, saved, deleted)
        report = await pilot_metrics(pool, day, day)
        assert "Встреч в CRM: 4" in report
        assert "В день встречи: 1 из 3 (33%)" in report
        assert "На следующий день: 1" in report and "Позже: 1" in report
        assert "Вне расчёта скорости: 1" in report
        print("PASS: pilot metrics exclude deleted meetings and use Moscow calendar dates")


asyncio.run(check())
