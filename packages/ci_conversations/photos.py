"""Keep small copies of staff profile photos from Microsoft 365. Display only.

Graph's User.Read.All, which the ingestion identity already holds to list users,
also covers their photos. People outside the tenant have none here.
"""

import base64
import logging
import re
import time
from collections import defaultdict
from collections.abc import Callable
from typing import Any
from urllib.parse import quote

import httpx

from ci_conversations.names import pages, phone
from ci_core.db import Connection

GRAPH = "https://graph.microsoft.com/v1.0/"
MAX_BYTES = 100_000
EVERY_HOURS = 23


def media_type(data: bytes) -> str | None:
    if len(data) > MAX_BYTES:
        return None
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    return None


def _get(
    http: httpx.Client, token: Callable[[], str], url: str, params: dict[str, Any] | None = None
) -> httpx.Response:
    for attempt in range(4):
        response = http.get(url, params=params, headers={"Authorization": "Bearer " + token()})
        if response.status_code not in {429, 503} or attempt == 3:
            break
        wait = response.headers.get("Retry-After", "")
        time.sleep(min(60, int(wait) if wait.isdecimal() else 2 ** (attempt + 1)))
    return response


def directory(http: httpx.Client, token: Callable[[], str]) -> dict[str, set[str]]:
    """Each account's id and every email address that belongs to it."""
    out: dict[str, set[str]] = {}
    url: str | None = GRAPH + "users"
    params: dict[str, Any] | None = {
        "$select": "id,mail,userPrincipalName,proxyAddresses",
        "$top": 999,
    }
    while url:
        if not url.startswith(GRAPH):
            raise ValueError("Invalid Graph page")
        response = _get(http, token, url, params)
        response.raise_for_status()
        page = response.json()
        for user in page["value"]:
            aliases = [
                a[5:] for a in user.get("proxyAddresses") or [] if a.lower().startswith("smtp:")
            ]
            out[user["id"]] = {
                a.lower()
                for a in (user.get("mail"), user.get("userPrincipalName"), *aliases)
                if a and "@" in a
            }
        url, params = page.get("@odata.nextLink"), None
    return out


def dialpad_phones(http: httpx.Client, key: str) -> dict[str, str]:
    """Phone digits -> email for Dialpad users, leaving out numbers two people share."""
    found: dict[str, set[str]] = defaultdict(set)
    for row in pages(http, key, "users"):
        emails = row.get("emails") or [row.get("email")]
        for number in row.get("phone_numbers") or []:
            if (digits := phone(number)) and emails and emails[0]:
                found[digits].add(str(emails[0]).lower())
    return {digits: next(iter(v)) for digits, v in found.items() if len(v) == 1}


def due(conn: Connection) -> bool:
    row = conn.execute(
        """SELECT coalesce(max(checked_at) < now()-make_interval(hours=>%s),true) AS due
        FROM profile_photos""",
        (EVERY_HOURS,),
    ).fetchone()
    return bool(row and row["due"])


def refresh(
    conn: Connection,
    http: httpx.Client,
    token: Callable[[], str],
    dialpad_key: str | None = None,
) -> dict[str, int]:
    people = directory(http, token)
    if not people:
        raise ValueError("Empty directory")
    counts = {"people": len(people), "photos": 0, "failed": 0}
    for user_id in people:
        base = GRAPH + "users/" + quote(user_id, safe="")
        image = kind = None
        for path in ("/photos/96x96/$value", "/photo/$value"):
            response = _get(http, token, base + path)
            if response.status_code != 404:
                break
        if response.status_code == 200:
            kind = media_type(response.content)
            image = response.content if kind else None
        elif response.status_code != 404:
            counts["failed"] += 1  # keep the earlier copy
            if response.status_code in {401, 403}:
                raise PermissionError(f"Graph refused profile photos: {response.status_code}")
            continue
        counts["photos"] += image is not None
        conn.execute(
            """INSERT INTO profile_photos(user_id,image,media_type) VALUES(%s,%s,%s)
            ON CONFLICT(user_id) DO UPDATE SET image=excluded.image,
              media_type=excluded.media_type,checked_at=now()""",
            (user_id, image, kind),
        )
        conn.commit()
    conn.execute("DELETE FROM profile_photos WHERE NOT user_id=ANY(%s)", (list(people),))
    owners = {a: uid for uid, addresses in people.items() for a in addresses}
    if dialpad_key:
        try:
            for digits, email in dialpad_phones(http, dialpad_key).items():
                if email in owners:
                    owners[digits] = owners[email]
        except httpx.HTTPError as exc:
            logging.warning("dialpad numbers for photos unavailable: %s", type(exc).__name__)
    conn.execute("DELETE FROM profile_photo_addresses")
    conn.execute(
        """INSERT INTO profile_photo_addresses(address,user_id)
        SELECT a,u FROM unnest(%s::text[],%s::text[]) x(a,u)
        JOIN profile_photos p ON p.user_id=u WHERE p.image IS NOT NULL""",
        (list(owners), list(owners.values())),
    )
    conn.commit()
    return counts


def lookup(conn: Connection, addresses: list[str]) -> dict[str, str]:
    """data: URLs for the asked addresses that have a photo."""
    asked: dict[str, list[str]] = defaultdict(list)
    for address in addresses[:100]:
        text = str(address).strip()[:320]
        key = text.lower() if "@" in text else phone(re.sub(r"[^\d+]", "", text))
        if key:
            asked[key].append(address)
    rows = conn.execute(
        """SELECT a.address,p.media_type,p.image FROM profile_photo_addresses a
        JOIN profile_photos p USING(user_id) WHERE a.address=ANY(%s) AND p.image IS NOT NULL""",
        (list(asked),),
    ).fetchall()
    return {
        original: f"data:{r['media_type']};base64,{base64.b64encode(r['image']).decode()}"
        for r in rows
        for original in asked[r["address"]]
    }
