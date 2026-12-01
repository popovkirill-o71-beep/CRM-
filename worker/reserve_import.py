import asyncio
import datetime as dt
import os
import re
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

from bot.storage import open_database
from worker.reserve_intake import FORMATS, LIMIT


async def import_snapshot(pool, path):
    added = existing = 0
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as source:
        rows = source.execute("SELECT source_key, author_id, filename, received_at, title, content FROM uploads")
        async with pool.acquire() as conn:
            for key, author, filename, received, title, content in rows:
                if (type(author) is not int or author <= 0 or
                        not re.fullmatch(rf"reserve:[1-9][0-9]*:{author}:[1-9][0-9]*", key) or
                        not 0 < len(filename) <= 240 or "/" in filename or "\\" in filename or chr(0) in filename or
                        Path(filename).suffix.lower() not in FORMATS or
                        not isinstance(content, bytes) or not 0 < len(content) <= LIMIT or
                        (title is not None and (len(title) > 200 or chr(0) in title))):
                    raise ValueError("Invalid row in reserve snapshot")
                timestamp = dt.datetime.fromisoformat(received)
                if timestamp.utcoffset() is None:
                    raise ValueError("Reserve upload timestamp needs a timezone")
                result = await conn.execute("""
                    INSERT INTO reserve_uploads(source_key,author_id,filename,received_at,title,content)
                    VALUES($1,$2,$3,$4,$5,$6) ON CONFLICT(source_key) DO NOTHING
                """, key, author, filename, timestamp, title, content)
                added += result == "INSERT 0 1"
                existing += result == "INSERT 0 0"
    return added, existing


async def main(path):
    pool = await open_database(int(os.environ["ADMIN_TELEGRAM_ID"]))
    try:
        added, existing = await import_snapshot(pool, path)
        print(f"Imported: {added}; previously imported: {existing}")
    finally:
        await pool.close()


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit("Usage: python -m worker.reserve_import SNAPSHOT")
    asyncio.run(main(Path(sys.argv[1])))
