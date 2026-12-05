import json
import logging
import os
from urllib.error import URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

logger = logging.getLogger(__name__)


def export_enabled():
    return bool(os.getenv("CRM_STUDY_SHEETS_URL") and os.getenv("CRM_STUDY_SHEETS_TOKEN"))


def export_study_row(row):
    endpoint = os.environ["CRM_STUDY_SHEETS_URL"]
    target = urlsplit(endpoint)
    if target.scheme != "https" or target.hostname != "script.google.com":
        logger.error("Study export endpoint must be a Google Apps Script HTTPS URL")
        return None
    payload = {
        "token": os.environ["CRM_STUDY_SHEETS_TOKEN"],
        "id": str(row["id"]),
        "partner": row["partner"],
        "step": row["next_step"],
        "due": row["due_on"].isoformat(),
    }
    request = Request(endpoint, json.dumps(payload).encode(), {"Content-Type": "application/json"})
    try:
        with urlopen(request, timeout=15) as response:
            result = json.loads(response.read(8192))
        status, sheet = result.get("status"), result.get("url", "")
        link = urlsplit(sheet)
        if status in {"created", "exists"} and link.scheme == "https" and link.hostname == "docs.google.com":
            logger.info("Study export meeting=%s status=%s", row["id"], status)
            return status, sheet
    except (URLError, OSError, ValueError, AttributeError, TypeError):
        pass
    logger.warning("Study export meeting=%s status=unconfirmed", row["id"])
    return None
