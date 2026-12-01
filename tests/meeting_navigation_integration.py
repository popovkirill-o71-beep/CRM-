import asyncio
import datetime as dt
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from aiogram.fsm.context import FSMContext
from aiogram.fsm.storage.base import StorageKey
from aiogram.fsm.storage.redis import RedisStorage

from bot import main as app
from bot.meeting_drafts import forget_draft, load_draft, track_meeting_draft


async def check():
    redis = RedisStorage.from_url(os.environ["REDIS_URL"])
    user = uuid4().int % 10**15
    state = FSMContext(redis, StorageKey(bot_id=user, chat_id=user, user_id=user))
    query = SimpleNamespace(answer=AsyncMock(), message=object(), from_user=SimpleNamespace(id=user))
    draft = {"title": "Встреча", "mode": "meeting", "day": "2026-12-01", "stream": "Бизнес-клубы",
             "filename": "test.txt", "file_id": "telegram-id", "source_key": "test-source", "next_step": "Позвонить"}
    try:
        menu = AsyncMock()
        await app.send_home(menu)
        buttons = [button.callback_data for row in menu.await_args.kwargs["reply_markup"].inline_keyboard for button in row]
        assert buttons[:6] == ["new_meeting", "archive:0", "partners", "my_steps:0", "materials:0", "helpdesk"]
        assert all(action not in buttons for action in ("meeting", "team", "search", "profile", "feedback"))

        await state.set_state(app.Flow.title)
        await state.set_data(draft)

        async def leave(event, data):
            await data["state"].clear()

        await track_meeting_draft(leave, query, {"state": state})
        assert await state.get_data() == {}
        assert await load_draft(state) == draft
        with (
            patch.object(app, "authorized", AsyncMock(return_value="member")),
            patch.object(app, "show_archive_screen", AsyncMock()) as screen,
        ):
            await app.new_meeting(query, state, None)
            chooser = screen.await_args.args[2].inline_keyboard
            assert any(b.callback_data == "resume_meeting" for row in chooser for b in row)
            await app.resume_meeting(query, state, SimpleNamespace(fetchval=AsyncMock(return_value=None)))
            assert await state.get_state() == app.Flow.preview.state
            assert (await state.get_data())["file_id"] == "telegram-id"
            assert "Позвонить" in screen.await_args.args[1]

            query.data = "prep:15"
            pool = SimpleNamespace(
                fetchrow=AsyncMock(side_effect=[{"name": "Партнёр"}, {
                    "id": 19, "title": "Первый разговор", "day": dt.date(2026, 11, 30), "summary": "Запрос партнёра"}]),
                fetch=AsyncMock(return_value=[{"id": 19, "next_step": "Написать", "due_on": dt.date(2026, 12, 3)}]),
            )
            await app.prepare_partner_meeting(query, pool)
            assert pool.fetchrow.await_args.args[1:] == (15, user, False)
            assert pool.fetch.await_args.args[1:] == (15, user, False)
            text = screen.await_args.args[1]
            assert all(expected in text for expected in ("Первый разговор", "Запрос партнёра", "Написать", "03.12.2026"))

        await forget_draft(state, "other-source")
        assert await load_draft(state) == draft
        await forget_draft(state, draft["source_key"])
        assert await load_draft(state) is None
    finally:
        await forget_draft(state)
        await state.clear()
        await redis.close()
    print("Main menu, draft after leaving the flow, restoration and partner brief verified")


asyncio.run(check())
