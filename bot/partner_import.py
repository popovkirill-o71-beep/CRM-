import io
from difflib import get_close_matches
from pathlib import Path
from xml.etree import ElementTree
from zipfile import ZipFile

from openpyxl import load_workbook


NAME_HEADERS = {"партнёр", "партнер", "название", "организация", "компания", "name"}
STREAM_HEADERS = {"направление", "стрим", "stream"}
STATUS_HEADERS = {"статус", "status"}
MAX_ROWS = 500


def key(value):
    return " ".join(str(value or "").casefold().split())


def table_rows(filename, content):
    suffix = Path(filename).suffix.lower()
    with ZipFile(io.BytesIO(content)) as archive:
        if sum(entry.file_size for entry in archive.infolist()) > 30 * 1024 * 1024:
            raise ValueError("Файл слишком большой после распаковки.")
        if suffix == ".docx":
            ns = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
            root = ElementTree.fromstring(archive.read("word/document.xml"))
            table = next(root.iter(ns + "tbl"), None)
            if table is None:
                raise ValueError("В Word нужна таблица с заголовком «Название».")
            return [
                [" ".join(node.text or "" for node in cell.iter(ns + "t")) for cell in row.findall(ns + "tc")]
                for row in table.findall(ns + "tr")[:MAX_ROWS + 2]
            ]
    if suffix != ".xlsx":
        raise ValueError("Для импорта подойдёт XLSX или DOCX с таблицей.")
    workbook = load_workbook(io.BytesIO(content), read_only=True, data_only=True, keep_links=False)
    try:
        return list(workbook.active.iter_rows(max_row=MAX_ROWS + 2, max_col=40, values_only=True))
    finally:
        workbook.close()


def prepare_import(rows, existing, streams, statuses):
    rows = [row for row in rows if any(key(value) for value in row)]
    if len(rows) < 2:
        raise ValueError("В таблице нужны заголовки и хотя бы одна строка данных.")
    if len(rows) - 1 > MAX_ROWS:
        raise ValueError(f"Разделите таблицу на файлы до {MAX_ROWS} строк.")
    headers = [key(value) for value in rows[0]]
    name_col = next((i for i, value in enumerate(headers) if value in NAME_HEADERS), None)
    stream_col = next((i for i, value in enumerate(headers) if value in STREAM_HEADERS), None)
    status_col = next((i for i, value in enumerate(headers) if value in STATUS_HEADERS), None)
    if name_col is None:
        raise ValueError("В первой строке нужна колонка «Название».")
    allowed_streams = {key(stream): stream for stream in streams}
    allowed_statuses = {key(status): status for status in statuses}
    candidates = set(existing)
    ready, skipped = [], []

    def cell(row, index):
        return str(row[index] or "").strip() if index is not None and index < len(row) else ""

    for number, row in enumerate(rows[1:], 2):
        name = cell(row, name_col)
        stream = cell(row, stream_col) or "Другое"
        status = cell(row, status_col) or "Лид"
        error = None
        if not 2 <= len(name) <= 120:
            error = "название должно содержать от 2 до 120 символов"
        elif key(stream) not in allowed_streams or key(status) not in allowed_statuses:
            error = "неизвестное направление или статус"
        elif key(name) in candidates:
            error = "название или алиас уже присутствует"
        elif get_close_matches(key(name), candidates, n=1, cutoff=0.94):
            error = "похоже на другую карточку"
        if error:
            skipped.append(f"Строка {number}: {name[:60] or 'без названия'} · {error}")
            continue
        candidates.add(key(name))
        ready.append((name, key(name), allowed_streams[key(stream)], allowed_statuses[key(status)]))
    return ready, skipped


async def apply_import(pool, rows):
    count = 0
    async with pool.acquire() as conn, conn.transaction():
        for name, name_key, stream, status in sorted(rows, key=lambda row: row[1]):
            await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended($1, 921))", name_key)
            inserted = await conn.fetchval("""
                INSERT INTO partners(name,name_key,stream,status)
                SELECT $1,$2,$3,$4 WHERE NOT EXISTS (SELECT 1 FROM partner_aliases WHERE alias_key=$2)
                ON CONFLICT(name_key) DO NOTHING RETURNING id
            """, name, name_key, stream, status)
            count += int(inserted is not None)
    return count


async def merge_partners(pool, admin_id, source_id, target_id):
    if source_id == target_id:
        return "missing"
    async with pool.acquire() as conn, conn.transaction():
        if not await conn.fetchval("SELECT 1 FROM employees WHERE telegram_id=$1 AND active AND role='admin'", admin_id):
            return "denied"
        await conn.execute("SELECT pg_advisory_xact_lock(200610)")
        old_key = await conn.fetchval("SELECT name_key FROM partners WHERE id=$1", source_id)
        if old_key is None:
            return "missing"
        await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended($1, 921))", old_key)
        await conn.fetch("SELECT id FROM meetings WHERE partner_id=$1 ORDER BY id FOR UPDATE", source_id)
        ids = await conn.fetch("SELECT id FROM partners WHERE id=ANY($1::bigint[]) ORDER BY id FOR NO KEY UPDATE",
                               [source_id, target_id])
        if len(ids) != 2:
            return "missing"
        reserved = await conn.fetchval("""
            SELECT count(DISTINCT owner_id) FROM reservations
            WHERE partner_id=ANY($1::bigint[]) AND expires_at>now()
        """, [source_id, target_id])
        if reserved > 1:
            return "reservation"
        await conn.execute("""
            UPDATE partners t SET contact=coalesce(t.contact,s.contact),
                telegram_username=coalesce(t.telegram_username,s.telegram_username),
                phone_number=coalesce(t.phone_number,s.phone_number),
                owner_id=coalesce(t.owner_id,s.owner_id),
                last_contact_at=greatest(t.last_contact_at,s.last_contact_at)
            FROM partners s WHERE t.id=$2 AND s.id=$1
        """, source_id, target_id)
        await conn.execute("UPDATE meetings SET partner_id=$2 WHERE partner_id=$1", source_id, target_id)
        await conn.execute("UPDATE notes SET partner_id=$2 WHERE partner_id=$1", source_id, target_id)
        await conn.execute("""
            INSERT INTO partner_aliases(partner_id,alias_key)
            SELECT $2::bigint,alias_key FROM partner_aliases WHERE partner_id=$1
            UNION SELECT $2::bigint,$3::text
            ON CONFLICT DO NOTHING
        """, source_id, target_id, old_key)
        await conn.execute("DELETE FROM partner_aliases WHERE partner_id=$1", source_id)
        await conn.execute("""
            INSERT INTO reservations(partner_id,owner_id,expires_at)
            SELECT $2,owner_id,expires_at FROM reservations WHERE partner_id=$1
            ON CONFLICT(partner_id) DO UPDATE SET owner_id=EXCLUDED.owner_id, expires_at=EXCLUDED.expires_at
            WHERE reservations.expires_at<EXCLUDED.expires_at
        """, source_id, target_id)
        await conn.execute("DELETE FROM reservations WHERE partner_id=$1", source_id)
        await conn.execute("UPDATE partner_merges SET target_id=$2 WHERE target_id=$1", source_id, target_id)
        await conn.execute("""
            INSERT INTO partner_merges(source_id,target_id,source_record,admin_id)
            SELECT id,$2,to_jsonb(partners),$3 FROM partners WHERE id=$1
        """, source_id, target_id, admin_id)
        await conn.execute("DELETE FROM partners WHERE id=$1", source_id)
    return "merged"
