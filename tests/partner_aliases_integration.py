import asyncio
import os

import asyncpg

from bot.main import add_partner_alias


async def check():
    pool = await asyncpg.create_pool(host="db", user="crm", database=os.environ["VERIFY_DB"],
                                     password=os.environ["POSTGRES_PASSWORD"])
    async with pool:
        await pool.execute("""INSERT INTO employees(telegram_id,role,stream) VALUES
            (-84001,'admin',NULL),(-84002,'lead','Test'),(-84003,'member','Test'),(-84004,'lead','Other')""")
        partner = await pool.fetchval("""INSERT INTO partners(name,name_key,stream)
            VALUES('Audit name','audit name','Test') RETURNING id""")
        another = await pool.fetchval("""INSERT INTO partners(name,name_key,stream)
            VALUES('Other name','other name','Other') RETURNING id""")
        assert await add_partner_alias(pool, -84003, partner, "historic name") == "denied"
        assert await add_partner_alias(pool, -84004, partner, "historic name") == "denied"
        assert await add_partner_alias(pool, -84002, partner, "other name") == "name"
        assert await add_partner_alias(pool, -84002, partner, "historic name") == "added"
        assert await add_partner_alias(pool, -84001, another, "historic name") == "alias"
        assert await pool.fetchval("SELECT partner_id FROM partner_aliases WHERE alias_key=$1", "historic name") == partner
        print("PASS: alias access, name conflict and cross-partner duplicate protection")


asyncio.run(check())
