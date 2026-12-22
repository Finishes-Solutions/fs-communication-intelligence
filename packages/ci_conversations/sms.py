"""Read a company Dialpad text records export in memory, without saving the CSV."""

import csv
import io
import logging
from datetime import UTC, datetime
from uuid import UUID

import httpx

from ci_conversations.pipeline import Item
from ci_conversations.providers import DIALPAD, dialpad_item


def parse_report(content: bytes, start: datetime, until: datetime) -> list[Item]:
    reader = csv.DictReader(io.StringIO(content.decode("utf-8-sig"), newline=""))
    fields = {"message_id", "date", "timezone", "target_id", "target_type", "encrypted_aes_text"}
    if not fields.issubset(reader.fieldnames or ()):
        raise ValueError("Expected Dialpad text records with message content")
    items: list[Item] = []
    skipped = 0
    for row in reader:
        dt = datetime.fromisoformat(row["date"])
        if row["timezone"] != "UTC" or dt.tzinfo is not None:
            raise ValueError("Request the Dialpad export in UTC")
        occurred = dt.replace(tzinfo=UTC)
        if not start <= occurred < until:
            continue
        if not row["message_id"].isdigit():
            raise ValueError("Missing Dialpad message identity")
        if not row["target_id"]:
            # Without a line there is no owner to authorize readers against.
            skipped += 1
            continue
        # Despite the column name, this is the plain text field in the
        # authorized records export. Keep MMS references transient.
        items.append(
            dialpad_item(
                {
                    "id": row["message_id"],
                    "created_date": occurred.isoformat(),
                    "target": {
                        "id": row["target_id"],
                        "type": row["target_type"],
                        "name": row.get("name"),
                        "email": row.get("email"),
                    },
                    "text_content": row["encrypted_aes_text"],
                    "mms_url": row.get("mms"),
                    "from_number": row.get("from_phone"),
                    "to_numbers": (row.get("to_phone") or "").split(","),
                    "direction": row.get("direction"),
                },
                history=True,
            )
        )
    if skipped > len(items):
        raise ValueError("Missing Dialpad line identity")
    if skipped:
        logging.warning("dialpad texts skipped, no line in the export: %d", skipped)
    if items and not any(item.lines for item in items):
        raise ValueError("No SMS content in export, verify company export access")
    return sorted(items, key=lambda i: i.occurred)


def download(http: httpx.Client, key: str, report_id: str) -> bytes | None:
    headers = {"Authorization": "Bearer " + key}
    response = http.get(
        DIALPAD + "stats/" + str(UUID(report_id)), headers=headers, follow_redirects=False
    )
    response.raise_for_status()
    data = response.json()
    if data["status"] == "processing":
        return None
    if data["status"] != "complete" or not data.get("download_url"):
        raise ValueError("Dialpad text export unavailable")
    url = httpx.URL(data["download_url"])
    if url.scheme != "https" or url.host != "dialpad.com" or url.port or url.userinfo:
        raise ValueError("Untrusted Dialpad export host")
    response = http.get(url, headers=headers, follow_redirects=False)
    if response.is_redirect:
        # The blob URL is signed. Do not forward the Dialpad bearer.
        blob = httpx.URL(response.headers["location"])
        if blob.scheme != "https" or blob.host != "blobs.dialpad.com" or blob.port or blob.userinfo:
            raise ValueError("Untrusted Dialpad storage host")
        response = http.get(blob, follow_redirects=False)
    response.raise_for_status()
    return response.content


def recent(
    http: httpx.Client, key: str, start: datetime, until: datetime, *, days: int = 2
) -> list[Item]:
    """Recheck the last two days for late exports and missed webhook deliveries."""
    import time

    response = http.post(
        DIALPAD + "stats",
        headers={"Authorization": "Bearer " + key},
        json={
            "export_type": "records",
            "stat_type": "texts",
            "days_ago_start": 0,
            "days_ago_end": days,
            "timezone": "UTC",
        },
        follow_redirects=False,
    )
    response.raise_for_status()
    report_id = response.json()["request_id"]
    for _ in range(30):
        time.sleep(20)
        data = download(http, key, report_id)
        if data is not None:
            return parse_report(data, start, until)
    raise TimeoutError("Dialpad is still preparing the text report")
