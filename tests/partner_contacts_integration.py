import asyncio
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock

import asyncpg

from bot.main import find_partner, normalize_phone_contact, normalize_telegram_contact


async def check():
    assert normalize_telegram_contact("https://t.me/Partner_Example/") == "partner_example"
    assert normalize_telegram_contact("https://t.me/+bad") is None
    assert normalize_phone_contact("+7 (900) 000-12-34") == "+79000001234"
    assert normalize_phone_contact("abc +79000001234") is None
    pool = await asyncpg.create_pool(host="db", user="crm", database=os.environ["VERIFY_DB"],
                                     password=os.environ["POSTGRES_PASSWORD"])
    async with pool:
        user = -83001
        await pool.execute("INSERT INTO employees(telegram_id,role) VALUES($1,'member')", user)
        partner_id = await pool.fetchval("""
            INSERT INTO partners(name,name_key,stream,telegram_username,phone_number)
            VALUES('Verification contact','verification contact','test','partner_example','+79000001234') RETURNING id
        """)
        state = SimpleNamespace(get_data=AsyncMock(return_value={}))
        message = SimpleNamespace(chat=SimpleNamespace(type="private"), from_user=SimpleNamespace(id=user),
                                  answer=AsyncMock())
        for query in ("@Partner_Example", "https://t.me/partner_example", "+7 (900) 000-12-34", "0001234"):
            message.text = query
            await find_partner(message, state, pool)
            markup = message.answer.call_args.kwargs["reply_markup"]
            assert any(button.callback_data == f"p:{partner_id}" for row in markup.inline_keyboard for button in row)
        print("PASS: partner discovery by Telegram and phone")


asyncio.run(check())
