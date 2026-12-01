import asyncio
import datetime as dt
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from bot import main as app


class Draft:
    def __init__(self):
        self.data = {
            "mode": "meeting", "partner_id": 10, "partner_name": "Partner",
            "stream": "Venture", "title": "Meeting", "day": "2026-12-01",
            "filename": "notes.docx", "file_id": "existing-file",
            "source_key": "telegram:1:2", "next_step": "Call", "due_on": "2026-12-05",
        }
        self.current = app.Flow.preview.state

    async def get_data(self):
        return dict(self.data)

    async def get_state(self):
        return self.current

    async def set_state(self, value):
        self.current = value.state

    async def update_data(self, **values):
        self.data.update(values)


async def check():
    state = Draft()
    message = SimpleNamespace(text="bot screen", from_user=SimpleNamespace(is_bot=True),
                              answer=AsyncMock(), edit_text=AsyncMock())
    query = SimpleNamespace(data="draft_edit:date", message=message, answer=AsyncMock())
    with patch.object(app, "authorized", AsyncMock(return_value="member")):
        await app.draft_navigation(query, state, None)
        assert state.current == app.Flow.date.state
        await app.ask_summary(message, state, dt.date(2026, 12, 2))
        assert state.current == app.Flow.preview.state
        assert state.data["file_id"] == "existing-file"
        assert state.data["title"] == "Meeting"
        assert state.data["day"] == "2026-12-02"
        query.data = "draft_edit:partner"
        await app.draft_navigation(query, state, None)
        await app.partner_action(message, state, None, {"id": 11, "name": "New", "stream": "Clubs"})
        assert state.current == app.Flow.preview.state and state.data["partner_id"] == 11
        assert state.data["file_id"] == "existing-file"
        query.data = "draft_edit:next"
        await app.draft_navigation(query, state, None)
        await app.skip_step(query, state, None)
        assert state.current == app.Flow.preview.state and state.data["due_on"] is None
    print("PASS: date/partner edits keep the original document; clearing a step clears its deadline")


asyncio.run(check())
