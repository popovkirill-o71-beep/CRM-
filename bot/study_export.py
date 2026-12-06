"""Versioned queue for refreshing already exported study meetings."""
import asyncio
import json
import logging
import os
from urllib.error import URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

logger = logging.getLogger(__name__)


def export_enabled():
    return bool(os.getenv("CRM_STUDY_SHEETS_URL") and os.getenv("CRM_STUDY_SHEETS_TOKEN"))


def export_study_row(row, mode="export"):
    endpoint = os.environ["CRM_STUDY_SHEETS_URL"]
    target = urlsplit(endpoint)
    if target.scheme != "https" or target.hostname != "script.google.com":
        logger.error("Study export endpoint must be a Google Apps Script HTTPS URL")
        return None
    payload = {"token": os.environ["CRM_STUDY_SHEETS_TOKEN"], "id": str(row["id"]), "mode": mode}
    if mode != "withdraw":
        due = row["due_on"]
        payload.update(partner=row["partner"] or "", step=row["next_step"] or "",
                       due=due.isoformat() if due else "", task_status=row["task_status"])
    request = Request(endpoint, json.dumps(payload).encode(), {"Content-Type": "application/json"})
    try:
        with urlopen(request, timeout=15) as response:
            result = json.loads(response.read(8192))
        status, sheet = result.get("status"), result.get("url", "")
        link = urlsplit(sheet)
        if status in {"created", "exists", "updated", "missing", "withdrawn"} and link.scheme == "https" and link.hostname == "docs.google.com":
            logger.info("Study export meeting=%s status=%s", row["id"], status)
            return status, sheet
    except (URLError, OSError, ValueError, AttributeError, TypeError):
        pass
    logger.warning("Study export meeting=%s status=unconfirmed", row["id"])
    return None


async def refresh_study_meeting(pool, meeting_id, *, create=False):
    async with pool.acquire() as conn, conn.transaction():
        # A manually triggered export and the queue must never write stale snapshots out of order.
        await conn.execute("SELECT pg_advisory_xact_lock($1)", -meeting_id)
        if not create:
            revision = await conn.fetchval(
                "SELECT revision FROM study_sheet_changes WHERE meeting_id=$1 AND due_at <= now()", meeting_id)
            if revision is None:
                return None
        row = await conn.fetchrow("""
            SELECT m.id, p.name AS partner, m.next_step, COALESCE(m.waiting_until,m.due_on) AS due_on,
                m.deleted_at IS NULL AND NOT m.confidential AND m.title LIKE '[ДЗ3] %' AS eligible,
                CASE WHEN NULLIF(btrim(m.next_step),'') IS NULL THEN 'Без следующего шага'
                     WHEN m.completed_at IS NOT NULL THEN 'Выполнен'
                     WHEN m.waiting_until IS NOT NULL THEN 'Ждём ответа'
                     ELSE 'Открыт' END AS task_status
            FROM meetings m LEFT JOIN partners p ON p.id=m.partner_id WHERE m.id=$1
        """, meeting_id)
        if create and (not row or not row["eligible"] or not row["partner"] or not row["next_step"] or not row["due_on"]):
            return "invalid", ""
        mode = "export" if create else "sync" if row and row["eligible"] else "withdraw"
        result = await asyncio.to_thread(export_study_row, dict(row) if mode != "withdraw" else {"id": meeting_id}, mode)
        if not create:
            if result:
                await conn.execute("DELETE FROM study_sheet_changes WHERE meeting_id=$1 AND revision=$2",
                                   meeting_id, revision)
            else:
                await conn.execute("""
                    UPDATE study_sheet_changes SET due_at=now()+interval '2 minutes'
                    WHERE meeting_id=$1 AND revision=$2
                """, meeting_id, revision)
        return result


async def study_sheet_worker(pool):
    while True:
        try:
            if export_enabled():
                changes = await pool.fetch("""
                    SELECT meeting_id FROM study_sheet_changes WHERE due_at<=now()
                    ORDER BY due_at LIMIT 8
                """)
                for change in changes:
                    await refresh_study_meeting(pool, change["meeting_id"])
        except Exception:
            logger.exception("Study sheet refresh failed")
        await asyncio.sleep(20)
