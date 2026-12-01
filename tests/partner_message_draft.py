import asyncio
from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs, urlsplit

from bot import main as app


async def check():
    partner = {"name": "Проект", "telegram_username": "partner_test", "phone_number": None}
    meeting = {"title": "Пилот & форум", "day": date(2026, 12, 1), "has_open_step": True}
    query = SimpleNamespace(data="partner_message:10", message=object(), answer=AsyncMock())
    with (
        patch.object(app, "authorized", AsyncMock(return_value="member")),
        patch.object(app, "show_archive_screen", AsyncMock()) as screen,
    ):
        pool = SimpleNamespace(fetchrow=AsyncMock(side_effect=[partner, meeting]))
        await app.draft_partner_message(query, pool)
        assert "AND NOT confidential" in pool.fetchrow.await_args.args[0]
        _, preview, markup = screen.await_args.args
        link, copy = markup.inline_keyboard[0]
        url = urlsplit(link.url)
        assert (url.hostname, url.path) == ("t.me", "/partner_test")
        draft = parse_qs(url.query)["text"][0]
        assert draft == copy.copy_text.text and draft in preview
        assert "Пилот & форум" in draft and "следующий шаг" in draft

        pool.fetchrow = AsyncMock(side_effect=[dict(partner, telegram_username=None), None])
        await app.draft_partner_message(query, pool)
        copy, = screen.await_args.args[2].inline_keyboard[0]
        assert copy.copy_text.text.startswith("Здравствуйте!") and "сотрудничество" in copy.copy_text.text
        assert "Проект —" not in app.partner_message_text(
            "Проект", dict(meeting, title="Проект — 2026-12-01"),
        )
    print("Draft preview, public meeting selection, Telegram link and copy fallback verified")


asyncio.run(check())
