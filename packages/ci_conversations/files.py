"""Copy only explicit attachments and screened transcript segments to the mail evidence store."""

import base64
import hashlib
import json
from collections import Counter
from collections.abc import Callable
from functools import partial
from typing import Any
from urllib.parse import quote, unquote

import httpx

from ci_conversations.pipeline import Item
from ci_conversations.providers import GRAPH, instant, uploads
from ci_core.db import Connection
from ci_processing.originals import OriginalStore, OriginalStoreError

LIMIT = 30 * 1024 * 1024
Row = dict[str, Any]


class Unavailable(Exception):
    """A reason safe to store. Never include a request URL."""


def _trusted(url: httpx.URL, microsoft: bool) -> bool:
    if url.scheme != "https" or url.port or url.userinfo:
        return False
    if microsoft:
        return url.host.endswith((".sharepoint.com", ".sharepoint.us", ".files.1drv.com"))
    return url.host in {"dialpad.com", "blobs.dialpad.com"}


def fetch(
    http: httpx.Client, url: str, token: str | None = None, *, drive_path: str | None = None
) -> tuple[bytes, str]:
    """Only Graph receives the Graph token. Follow one trusted storage redirect."""
    target = httpx.URL(url)
    if not _trusted(target, token is not None):
        raise Unavailable("unsupported_host")
    headers = {}
    if token is not None:
        encoded = base64.urlsafe_b64encode(url.encode()).decode().rstrip("=")
        target = httpx.URL(GRAPH + (drive_path or ("shares/u!" + encoded + "/driveItem/content")))
        headers["Authorization"] = "Bearer " + token
    elif target.host != "dialpad.com" or not target.path.startswith("/blob/"):
        raise Unavailable("unsupported_media")
    for _ in range(2):
        with http.stream("GET", target, headers=headers, follow_redirects=False) as r:
            if r.is_redirect:
                target = httpx.URL(r.headers.get("location", ""))
                if not _trusted(target, token is not None):
                    raise Unavailable("unsupported_redirect")
                headers = {}
                continue
            if r.status_code != 200:
                raise Unavailable("http_" + str(r.status_code))
            media = r.headers.get("content-type", "application/octet-stream").split(";")[0].lower()
            if media in {"text/html", "application/json"}:
                raise Unavailable("unexpected_type")
            buf = bytearray()
            for block in r.iter_bytes(chunk_size=65536):
                if len(buf) + len(block) > LIMIT:
                    raise Unavailable("too_large")
                buf.extend(block)
            if not buf:
                raise Unavailable("empty")
            return bytes(buf), media
    raise Unavailable("redirect_limit")


def _save(
    conn: Connection,
    store: OriginalStore,
    vid: Any,
    kind: str,
    name: str,
    read: Callable[[], tuple[bytes, str]],
) -> str:
    try:
        data, media = read()
        if len(data) > LIMIT:
            raise Unavailable("too_large")
        digest = hashlib.sha256(data).hexdigest()
        store.put(digest, data, media)
        values: tuple[Any, ...] = (digest, len(data), media, None)
    except (Unavailable, OriginalStoreError, httpx.HTTPError, httpx.InvalidURL, ValueError) as exc:
        values = (None, None, None, str(exc) if isinstance(exc, Unavailable) else "transfer")
    conn.execute(
        """INSERT INTO conversation_files
        (version_id,kind,name,sha256,size_bytes,content_type,failure)
        VALUES (%s,%s,%s,%s,%s,%s,%s) ON CONFLICT(version_id,kind,name) DO UPDATE SET
        sha256=excluded.sha256,size_bytes=excluded.size_bytes,content_type=excluded.content_type,
        failure=excluded.failure,checked_at=now() WHERE conversation_files.sha256 IS NULL""",
        (vid, kind, name, *values),
    )
    return values[-1] or "stored"


def copy_mms(
    conn: Connection, store: OriginalStore, cid: Any, item: Item, http: httpx.Client
) -> Counter[str]:
    # The export can arrive later than a richer signed SMS event. Bind evidence to
    # the already published version and line, without rewriting its participants.
    counts: Counter[str] = Counter()
    row = conn.execute(
        """SELECT c.active_version_id AS vid FROM published_conversations c
        JOIN source_scopes s ON c.scope_id=s.id
        WHERE c.connection_id=%s AND c.provider='dialpad' AND c.native_id=%s
        AND c.kind='chat_message' AND s.native_scope_id=%s AND
        date_trunc('second',c.occurred_at)=date_trunc('second',%s::timestamptz)""",
        (cid, item.native_id, item.scope, item.occurred),
    ).fetchone()
    if not row:
        return counts
    vid = row["vid"]
    conn.execute(
        """UPDATE conversation_versions SET details=jsonb_set(details,'{files}',%s::jsonb)
        WHERE version_id=%s AND NOT details ? 'files'""",
        (json.dumps(item.details["files"]), vid),
    )
    for name, url in zip(item.details["files"], item.media, strict=True):
        if not conn.execute(
            """SELECT 1 FROM conversation_files WHERE version_id=%s
            AND kind='mms' AND name=%s AND sha256 IS NOT NULL""",
            (vid, name),
        ).fetchone():
            counts[_save(conn, store, vid, "mms", name, partial(fetch, http, url))] += 1
    return counts


def teams_file(http: httpx.Client, token: str, row: Row) -> tuple[bytes, str]:
    # Re-read the exact message. Older content, renamed files, links and tombstones
    # must never silently bind to another message revision.
    parts = [quote(p, safe="") for p in row["native_id"].split("/")]
    if len(parts) == 3:
        chat, _, mid = parts
        path = f"chats/{chat}/messages/{mid}"
    elif len(parts) == 4:
        team, channel, parent, mid = parts
        path = f"teams/{team}/channels/{channel}/messages/"
        path += mid if parent == "-" else f"{parent}/replies/{mid}"
    else:
        raise Unavailable("invalid_message")
    res = http.get(
        GRAPH + path, headers={"Authorization": "Bearer " + token}, follow_redirects=False
    )
    if res.status_code != 200:
        raise Unavailable("message_" + str(res.status_code))
    record = res.json()
    if (
        record.get("deletedDateTime")
        or str(record.get("id")) != mid
        or instant(record.get("lastModifiedDateTime") or record["createdDateTime"])
        != row["modified_at"]
    ):
        raise Unavailable("message_changed")
    url = uploads(record).get(row["name"])
    if not url:
        raise Unavailable("no_upload")
    try:
        return fetch(http, url, token)
    except Unavailable as exc:
        if str(exc) not in {"http_400", "http_403", "http_404"}:
            raise
        # A paperclip upload can have a direct library URL instead of a sharing link.
        # Match the actual drive URL before resolving the path. Never guess a file by name.
        sender = ((record.get("from") or {}).get("user") or {}).get("id")
        if len(parts) == 3 and not sender:
            raise
        owner = "users/" + quote(str(sender), safe="") if len(parts) == 3 else "groups/" + parts[0]
        drive = http.get(
            GRAPH + owner + "/drive?$select=webUrl,id",
            headers={"Authorization": "Bearer " + token},
            follow_redirects=False,
        )
        if drive.status_code != 200:
            raise Unavailable("drive_" + str(drive.status_code)) from None
        root = httpx.URL(drive.json()["webUrl"])
        target = httpx.URL(url)
        base = unquote(root.path).rstrip("/") + "/"
        relative = unquote(target.path).removeprefix(base)
        if (
            root.host != target.host
            or not unquote(target.path).startswith(base)
            or any(bit in {"", ".", ".."} for bit in relative.split("/"))
        ):
            raise Unavailable("drive_mismatch") from None
        return fetch(
            http,
            url,
            token,
            drive_path=owner + "/drive/root:/" + quote(relative, safe="/") + ":/content",
        )


def transcript_bytes(conn: Connection, row: Row) -> tuple[bytes, str]:
    parts = conn.execute(
        """SELECT text,start_ms FROM transcript_segments
        WHERE version_id=%s ORDER BY seq""",
        (row["vid"],),
    ).fetchall()
    if not parts:
        raise Unavailable("no_transcript")
    lines = [row["title"], row["occurred_at"].isoformat(), "Communication ID  " + str(row["id"])]
    for part in parts:
        seconds = (part["start_ms"] or 0) // 1000
        prefix = f"[{seconds // 60}:{seconds % 60:02}] " if part["start_ms"] is not None else ""
        lines.append(prefix + part["text"])
    return "\n\n".join(lines).encode(), "text/plain"


def capture(
    conn: Connection,
    store: OriginalStore,
    cid: Any,
    http: httpx.Client,
    token: Callable[[], str] | None = None,
) -> dict[str, int]:
    # Select a bounded page of *published* files. Retries have a cooldown.
    rows = conn.execute(
        """SELECT c.id,c.native_id,c.active_version_id AS vid,c.occurred_at,
        c.title,v.modified_at,n.name,c.provider
        FROM published_conversations c
        JOIN conversation_versions v ON v.version_id=c.active_version_id
        CROSS JOIN LATERAL jsonb_array_elements_text(CASE
          WHEN c.provider='teams' THEN c.details->'files'
          WHEN c.kind IN ('call','meeting') THEN jsonb_build_array(
             initcap(c.provider)||' transcript '||to_char(c.occurred_at AT TIME ZONE 'UTC',
             'YYYY-MM-DD HH24-MI-SS')||' UTC.txt') END) AS n(name)
        LEFT JOIN conversation_files f ON f.version_id=c.active_version_id AND f.name=n.name
        WHERE c.connection_id=%s AND (f.version_id IS NULL OR
           (f.failure IS NOT NULL AND f.failure NOT IN ('too_large','no_upload','no_transcript')
            AND f.checked_at < now() - CASE WHEN f.failure IN ('http_403','message_429','http_429')
                   THEN interval '5 minutes'
                   ELSE interval '30 minutes' END))
        ORDER BY f.checked_at NULLS FIRST,c.occurred_at DESC LIMIT 150""",
        (cid,),
    ).fetchall()
    conn.commit()
    counts: Counter[str] = Counter()
    for row in rows:
        if row["provider"] == "teams":
            if not token:
                raise ValueError("Missing Teams identity")
            value = token()
            result = _save(
                conn,
                store,
                row["vid"],
                "upload",
                row["name"],
                partial(teams_file, http, value, row),
            )
        else:
            result = _save(
                conn,
                store,
                row["vid"],
                "transcript",
                row["name"],
                partial(transcript_bytes, conn, row),
            )
        counts[result] += 1
        conn.commit()
    return dict(counts)
