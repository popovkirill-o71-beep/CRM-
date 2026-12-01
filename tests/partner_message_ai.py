import asyncio
import io
import json
from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from bot import main as app, partner_message_ai as ai


CONFIG = {"CRM_PARTNER_AI_ENABLED": "true", "OPENROUTER_API_KEY": "test-token"}


def check_requests():
    cases = [
        ("Здравствуйте! Удобно продолжить разговор?", False, "stop", True),
        ("Здравствуйте! Вернёмся к теме «[ТЕМА]»?", True, "stop", True),
        ("Здравствуйте!", True, "stop", False),
        ("Здравствуйте! [ТЕМА] [ТЕМА]", True, "stop", False),
        ("Здравствуйте! [ТЕМА]", False, "stop", False),
        ("Обсудим 12 декабря?", False, "stop", False),
        ("https://example.org", False, "stop", False),
        ("Здравствуйте!", False, "length", False),
        ("", False, "stop", False),
        ("А" * 171, False, "stop", False),
        (None, False, "stop", False),
    ]
    with patch.dict("os.environ", CONFIG):
        for content, topic, reason, valid in cases:
            response = {"choices": [{"finish_reason": reason, "message": {"content": content}}]}
            with patch.object(ai, "urlopen", return_value=io.BytesIO(json.dumps(response).encode())) as urlopen:
                assert bool(ai.rewrite_partner_message("next_step", topic)) == valid
                request = urlopen.call_args.args[0]
                sent = json.loads(request.data)
                assert request.full_url == "https://openrouter.ai/api/v1/chat/completions"
                assert sent["model"] == "google/gemma-4-26b-a4b-it:free"
                assert sent["provider"] == {"only": ["google-ai-studio"], "allow_fallbacks": False}
        with patch.object(ai, "urlopen", side_effect=TimeoutError):
            assert ai.rewrite_partner_message("intro", False) is None
        with patch.dict("os.environ", {"OPENROUTER_API_KEY": ""}):
            assert ai.configuration() is None


async def check_screen():
    partner = {"name": "Внутреннее имя", "telegram_username": "test_partner", "phone_number": None}
    meeting = {"title": "Закрытое название проекта", "day": date(2026, 12, 1), "has_open_step": True}
    query = SimpleNamespace(data="partner_message:10:ai", message=object(), answer=AsyncMock())
    pool = SimpleNamespace(fetchrow=AsyncMock(side_effect=[partner, meeting, partner, meeting, partner, meeting]))
    with (
        patch.dict("os.environ", CONFIG),
        patch.object(app, "authorized", AsyncMock(return_value="admin")) as authorized,
        patch.object(app, "rewrite_partner_message", return_value="Здравствуйте! Обсудим «[ТЕМА]»?") as rewrite,
        patch.object(app, "show_archive_screen", AsyncMock()) as screen,
    ):
        await app.draft_partner_message(query, pool)
        rewrite.assert_called_once_with("next_step", True)
        assert meeting["title"] in screen.await_args.args[1]
        rewrite.return_value = None
        await app.draft_partner_message(query, pool)
        assert "Показан обычный шаблон" in screen.await_args.args[1]
        rewrite.reset_mock()
        authorized.return_value = "member"
        await app.draft_partner_message(query, pool)
        rewrite.assert_not_called()


check_requests()
asyncio.run(check_screen())
print("AI request validation, admin gate, on-server topic substitution and outage fallback verified")
