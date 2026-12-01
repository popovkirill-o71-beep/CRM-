import asyncio
import datetime as dt
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from bot import main as app, storage
from worker.reserve_import import import_snapshot
from worker.reserve_intake import snapshot, store_upload


async def check():
    author = 42
    content = "Цель: обсудить форум".encode()
    test_db = os.environ["CRM_VERIFY_DB"]
    assert test_db.startswith("crm_reserve_verify_")
    with TemporaryDirectory() as directory:
        path = Path(directory) / "live.sqlite"
        exported = Path(directory) / "snapshot.sqlite"
        message = SimpleNamespace(from_user=SimpleNamespace(id=author), message_id=9,
                                  caption="Forum", date=dt.datetime.now(dt.timezone.utc))

        # Acceptance and export run before connecting to PostgreSQL.
        store_upload(path, bot_id=100, message=message, filename="notes.txt", content=content)
        store_upload(path, bot_id=100, message=message, filename="notes.txt", content=content)
        snapshot(path, exported)

        create_pool = storage.asyncpg.create_pool

        def isolated_pool(*args, **kwargs):
            kwargs["database"] = test_db
            return create_pool(*args, **kwargs)

        with patch.object(storage.asyncpg, "create_pool", isolated_pool):
            pool = await storage.open_database(author)
        try:
            assert await import_snapshot(pool, exported) == (1, 0)
            assert await import_snapshot(pool, exported) == (0, 1)
            row = await pool.fetchrow("SELECT id,filename,source_key FROM reserve_uploads")
            data = dict(row)
            data.update(reserve_upload_id=row["id"], reserve_use_original=True, title="Forum",
                        day="2026-12-01", stream="Вся команда", confidential=True)

            try:
                await app.read_draft(None, data, pool, author + 1)
            except ValueError:
                pass
            else:
                raise AssertionError("Another employee can read the original")

            query = SimpleNamespace(answer=AsyncMock(), message=SimpleNamespace(answer=AsyncMock()),
                                    from_user=SimpleNamespace(id=author))
            state = SimpleNamespace(get_data=AsyncMock(return_value=data), clear=AsyncMock())
            with patch.object(app, "authorized", AsyncMock(return_value="admin")):
                await app.save(query, state, pool, None, author)
                await app.save(query, state, pool, None, author)
            assert await pool.fetchval("SELECT count(*) FROM meetings") == 1
            assert await pool.fetchval("SELECT content FROM attachments") == content
            assert await pool.fetchval("SELECT content IS NULL AND meeting_id IS NOT NULL FROM reserve_uploads")
            assert await import_snapshot(pool, exported) == (0, 1)
        finally:
            await pool.close()
    print("Reserve acceptance, import, access control, attachment and replay verified")


asyncio.run(check())
