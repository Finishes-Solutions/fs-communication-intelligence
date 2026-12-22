"""Resolve Dialpad display names. These never participate in authorization or threading."""

import json
import re
from collections import defaultdict
from collections.abc import Iterator
from datetime import datetime, timedelta
from typing import Any

import httpx

from ci_conversations.providers import Row, _dialpad_get, _label, department, dialpad_item
from ci_core.db import Connection


def phone(number: Any) -> str:
    digits = re.sub(r"\D", "", str(number or ""))
    if len(digits) == 10:
        digits = "1" + digits
    return digits if 10 <= len(digits) <= 15 else ""


def pages(http: httpx.Client, key: str, path: str, **params: Any) -> Iterator[Row]:
    seen = set()
    while True:
        resp = _dialpad_get(http, path, {"Authorization": "Bearer " + key}, params)
        resp.raise_for_status()
        data = resp.json()
        yield from data.get("items", [])
        cursor = data.get("cursor")
        if not cursor:
            return
        if cursor in seen:
            raise ValueError("Repeated Dialpad page")
        params["cursor"] = cursor
        seen.add(cursor)


def directory(http: httpx.Client, key: str, *, shared: bool = True) -> dict[str, str]:
    labels: dict[str, set[str]] = defaultdict(set)
    for path, options in [("users", {}), ("contacts", {"include_local": "false"})]:
        if not shared and path == "contacts":
            continue
        for row in pages(http, key, path, **options):
            name = _label(row.get("display_name") or row.get("company_name"))
            if not name or not any(c.isalpha() for c in name):
                continue
            for number in (
                row.get("phone_numbers") or row.get("phones") or [row.get("primary_phone")]
            ):
                if normalized := phone(number):
                    labels[normalized].add(name)
    return {k: next(iter(v)) for k, v in labels.items() if len(v) == 1}


def enrich(details: Row, numbers: dict[str, str], call: Row | None = None) -> Row:
    def label(p: Row) -> Row:
        address = str(p.get("address") or "").strip("[]' \"")
        name = numbers.get(phone(address)) or p.get("name") or ""
        return {**p, "name": name, "address": address}

    sender = details.get("sender") or {}
    recipients = details.get("recipients") or []
    if call:
        sender = call["sender"]
        recipients = call["recipients"]
    return {**details, "sender": label(sender), "recipients": [label(p) for p in recipients]}


def refresh(
    conn: Connection,
    http: httpx.Client,
    key: str,
    cid: Any,
    since: datetime,
    until: datetime,
    *,
    include_calls: bool = False,
    shared: bool = True,
) -> dict[str, int]:
    numbers = directory(http, key, shared=shared)
    calls = {}
    if include_calls:
        start = since
        while start < until:
            end = min(until, start + timedelta(days=14))
            for call in pages(
                http,
                key,
                "call",
                started_after=int(start.timestamp() * 1000) - 1,
                started_before=int(end.timestamp() * 1000),
            ):
                record = dialpad_item(call, [])
                calls[record.native_id] = record.details
            start = end
    rows = conn.execute(
        """SELECT active_version_id AS vid,native_id,details FROM published_conversations
        WHERE connection_id=%s AND provider='dialpad' AND occurred_at >= %s""",
        (cid, since),
    ).fetchall()
    updates = []
    for row in rows:
        details = row["details"]
        new = enrich(details, numbers, calls.get(row["native_id"]))
        if details != new:
            updates.append({"new_value": new, "vid": str(row["vid"]), "old_value": details})
    # A concurrent edit wins. Never move a cursor, rewrite participants or send a signal.
    for start_at in range(0, len(updates), 200):
        conn.execute(
            """UPDATE conversation_versions v SET details=d.new_value
            FROM jsonb_to_recordset(%s::jsonb) d(vid uuid,old_value jsonb,new_value jsonb)
            WHERE v.version_id=d.vid AND v.details=d.old_value""",
            (json.dumps(updates[start_at : start_at + 200]),),
        )
    conn.commit()
    return {"updated": len(updates)}


def label_departments(
    conn: Connection, http: httpx.Client, key: str, cid: Any, since: datetime, until: datetime
) -> dict[str, int]:
    """Add the department to stored calls and texts. No text is read again or re-embedded."""
    from ci_conversations.sms import recent

    found: dict[str, str] = {}
    start = since
    while start < until:
        end = min(until, start + timedelta(days=14))
        for call in pages(
            http,
            key,
            "call",
            started_after=int(start.timestamp() * 1000) - 1,
            started_before=int(end.timestamp() * 1000),
        ):
            if name := department(call):
                found["call:" + str(call["call_id"])] = name
        start = end
    for text in recent(http, key, since, until, days=min(365, (until - since).days + 1)):
        if text.details.get("department"):
            found[text.native_id] = str(text.details["department"])
    updated = conn.execute(
        """UPDATE conversation_versions v
        SET details=v.details||jsonb_build_object('department',d.value)
        FROM jsonb_each_text(%s::jsonb) d
        JOIN communications c ON c.native_id=d.key AND c.connection_id=%s
          AND c.dataset_key=ci.active_dataset()
        JOIN communication_versions cv ON cv.communication_id=c.id
        WHERE v.version_id=cv.id AND v.details->>'department' IS DISTINCT FROM d.value""",
        (json.dumps(found), cid),
    ).rowcount
    conn.commit()
    return {"found": len(found), "updated": updated}
