import asyncio
import os
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path

from aiogram import Bot, Dispatcher, F
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import CommandStart


LIMIT = 10 * 1024 * 1024
FORMATS = {".docx", ".pdf", ".md", ".txt"}
SCHEMA = """
CREATE TABLE IF NOT EXISTS uploads (
    source_key TEXT PRIMARY KEY,
    author_id INTEGER NOT NULL,
    filename TEXT NOT NULL,
    received_at TEXT NOT NULL,
    title TEXT,
    content BLOB NOT NULL
)
"""


def store_upload(path, *, bot_id, message, filename, content):
    if not content or len(content) > LIMIT:
        raise ValueError("Invalid document size")
    key = f"reserve:{bot_id}:{message.from_user.id}:{message.message_id}"
    title = (message.caption or "").replace(chr(0), "").strip()[:200] or None
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute(SCHEMA)
        conn.execute("INSERT OR IGNORE INTO uploads VALUES (?, ?, ?, ?, ?, ?)",
                     (key, message.from_user.id, filename, message.date.isoformat(), title, content))


def snapshot(source, destination):
    if destination.exists():
        raise FileExistsError(destination)
    with tempfile.NamedTemporaryFile(dir=destination.parent, delete=False) as temporary:
        path = Path(temporary.name)
    try:
        with closing(sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True)) as live:
            with closing(sqlite3.connect(path)) as copy:
                live.backup(copy)
        os.link(path, destination)
    finally:
        path.unlink(missing_ok=True)


async def run():
    os.umask(0o077)
    staff = {int(value) for value in Path(os.environ["RESERVE_STAFF_FILE"]).read_text().split()}
    if not staff or min(staff) <= 0:
        raise ValueError("Configure positive Telegram IDs for forum staff")
    path = Path(os.environ.get("RESERVE_DB", "/reserve/uploads.sqlite"))
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute(SCHEMA)

    dispatcher = Dispatcher()
    private = F.chat.type == "private"
    allowed = F.from_user.id.in_(staff)

    @dispatcher.message(private, allowed, CommandStart())
    async def start(message):
        await message.answer("Аварийный приём конспектов. Пришлите один файл DOCX, PDF, MD или TXT до 10 МБ. "
                             "Тему можно добавить в подпись. После восстановления CRM файл появится в резервных черновиках.")

    @dispatcher.message(private, allowed, F.document)
    async def receive(message, bot):
        document = message.document
        filename = Path((document.file_name or "").replace("\\", "/")).name.replace(chr(0), "")[:240]
        if Path(filename).suffix.lower() not in FORMATS or (document.file_size or 0) > LIMIT:
            await message.answer("Пришлите DOCX, PDF, MD или TXT до 10 МБ.")
            return
        try:
            buffer = await bot.download(document)
            await asyncio.to_thread(store_upload, path, bot_id=bot.id, message=message,
                                    filename=filename, content=buffer.getvalue())
        except (OSError, sqlite3.Error, TelegramAPIError, ValueError):
            await message.answer("Сохранение не подтверждено. Оставьте файл у себя и попробуйте отправить его ещё раз.")
            return
        await message.answer("✅ Файл записан в аварийную очередь.")

    @dispatcher.message(private, allowed)
    async def ask_for_document(message):
        await message.answer("Отправьте конспект одним файлом DOCX, PDF, MD или TXT до 10 МБ.")

    async with Bot(os.environ["RESERVE_BOT_TOKEN"]) as bot:
        identity = await bot.get_me()
        expected = os.environ["RESERVE_BOT_USERNAME"].lstrip("@").casefold()
        if not identity.username or identity.username.casefold() != expected or expected == "vasheideihsespb_bot":
            raise ValueError("Use the token and username of the separate reserve bot")
        await dispatcher.start_polling(bot, handle_as_tasks=False, close_bot_session=False)


if __name__ == "__main__":
    import sys

    if len(sys.argv) == 4 and sys.argv[1] == "snapshot":
        snapshot(Path(sys.argv[2]), Path(sys.argv[3]))
    elif len(sys.argv) == 1:
        asyncio.run(run())
    else:
        raise SystemExit("Usage: python -m worker.reserve_intake [snapshot SOURCE DESTINATION]")
