import datetime as dt
import io
import os
import sqlite3
from pathlib import Path
from xml.etree import ElementTree
from zipfile import ZipFile

import asyncpg
from pypdf import PdfReader


def extract_text(filename, content):
    suffix = Path(filename).suffix.lower()
    if suffix == ".docx":
        ns = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
        with ZipFile(io.BytesIO(content)) as archive:
            entry = archive.getinfo("word/document.xml")
            if entry.file_size > 16 * 1024 * 1024:
                raise ValueError("Документ слишком большой после распаковки.")
            document = ElementTree.fromstring(archive.read(entry))
        return "\n".join("".join(node.text or "" for node in paragraph.iter(ns + "t"))
                         for paragraph in document.iter(ns + "p"))
    if suffix == ".pdf":
        return "\n".join(page.extract_text() or "" for page in PdfReader(io.BytesIO(content)).pages)
    if suffix in {".txt", ".md"}:
        return content.decode("utf-8-sig")
    raise ValueError("Поддерживаются DOCX, PDF, TXT и MD.")


async def open_database(admin):
    pool = await asyncpg.create_pool(host="db", user="crm", database="crm",
                                     password=os.environ["POSTGRES_PASSWORD"])
    try:
        async with pool.acquire() as conn, conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock(200601)")
            await conn.execute("CREATE TABLE IF NOT EXISTS schema_versions (version TEXT PRIMARY KEY)")
            for path in sorted(Path("migrations").glob("*.sql")):
                if not await conn.fetchval("SELECT 1 FROM schema_versions WHERE version=$1", path.name):
                    await conn.execute(path.read_text(encoding="utf-8"))
                    await conn.execute("INSERT INTO schema_versions VALUES($1)", path.name)
            await conn.execute("""
                INSERT INTO employees(telegram_id, role) VALUES ($1, 'admin')
                ON CONFLICT(telegram_id) DO UPDATE SET role='admin', active=TRUE
            """, admin)
        return pool
    except BaseException:
        await pool.close()
        raise


async def import_legacy(pool, path):
    source = Path(path).resolve()
    with sqlite3.connect(source.as_uri() + "?mode=ro", uri=True) as old:
        old.row_factory = sqlite3.Row
        partners = old.execute("SELECT * FROM partners").fetchall()
        meetings = old.execute("SELECT * FROM meetings").fetchall()
    imported = 0
    async with pool.acquire() as conn, conn.transaction():
        await conn.execute("SELECT pg_advisory_xact_lock(200602)")
        mapping = {}
        for partner in partners:
            mapping[partner["id"]] = await conn.fetchval("""
                INSERT INTO partners(name, name_key, stream) VALUES($1,$2,$3)
                ON CONFLICT(name_key) DO UPDATE SET name_key=EXCLUDED.name_key RETURNING id
            """, partner["name"], partner["name_key"], partner["category"])
        for meeting in meetings:
            document = meeting["document"]
            try:
                summary = extract_text(meeting["filename"], document)
            except Exception:
                summary = ""
            meeting_id = await conn.fetchval("""
                INSERT INTO meetings(partner_id,title,stream,day,author_id,summary,source_key)
                VALUES($1,$2,$3,$4,$5,$6,$7)
                ON CONFLICT(source_key) DO NOTHING RETURNING id
            """, mapping.get(meeting["partner_id"]), meeting["title"], meeting["category"],
                dt.date.fromisoformat(meeting["day"]), meeting["employee_id"], summary,
                f"prototype:{meeting['employee_id']}:{meeting['upload_id']}")
            if meeting_id is not None:
                await conn.execute("INSERT INTO attachments(meeting_id,filename,content) VALUES($1,$2,$3)",
                                   meeting_id, meeting["filename"], document)
                imported += 1
                if partner_id := mapping.get(meeting["partner_id"]):
                    await conn.execute("UPDATE partners SET last_contact_at=GREATEST(last_contact_at,$1) WHERE id=$2",
                                       dt.date.fromisoformat(meeting["day"]), partner_id)
    return imported
