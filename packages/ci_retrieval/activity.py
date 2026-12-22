"""The activity log: what the audit trail records about each retrieval call, and
the console's page that reads it (Matthew, 2026-12-17; migration 0044).

Recording. Every retrieval call already writes an ``audit_events`` row (who, when,
action, ids returned). The entry points set ``current`` for the duration of a
call, and ``ci_retrieval.search._audit`` adds to the row what it says:

- ``source``: ``mcp`` (an AI platform), ``console`` or ``link``;
- ``request``: the tool or console call and its arguments, search words included
  (``None`` when ``AUDIT_REQUEST_DAYS`` is 0). The database empties it after
  that many days (``ci.purge_audit_requests``).

Nothing here is logged: arguments go to the table only.

Reading. ``events``, ``people`` and ``direct_grants`` run as ``ci_operator`` for
console admins. Email subjects are never read here; the console looks an event's
emails up through the admin's own authorized retrieval.
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, Literal

from ci_core.db import Connection

Source = Literal["mcp", "console", "link"]
SOURCES: tuple[Source, ...] = ("mcp", "console", "link")
# Limits on what one row keeps of a call's arguments.
MAX_TEXT = 500
MAX_ITEMS = 50


@dataclass(frozen=True)
class Call:
    source: Source
    request: dict[str, Any] | None = None


current: ContextVar[Call | None] = ContextVar("ci_audit_call", default=None)


def _kept(value: Any) -> Any:
    if isinstance(value, str):
        return value[:MAX_TEXT]
    if isinstance(value, bool | int | float):
        return value
    if isinstance(value, list | tuple):
        return [_kept(v) for v in value[:MAX_ITEMS]]
    return str(value)[:MAX_TEXT]


def request_of(name: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
    """What a call asked, as stored: its name and the arguments that were given
    (empty ones left out, long ones cut)."""
    args = {str(k): _kept(v) for k, v in arguments.items() if v is not None and v != "" and v != []}
    return {"call": name, "args": args}


@contextmanager
def recording(source: Source, request: dict[str, Any] | None = None) -> Iterator[None]:
    """Audit rows written inside the block carry this source and request."""
    token = current.set(Call(source, request))
    try:
        yield
    finally:
        current.reset(token)


_ready = False


def columns_ready(conn: Connection) -> bool:
    """True once migration 0044 is applied (noted once per process; it is never
    undone). Until then audit rows are written as before."""
    global _ready
    if not _ready:
        row = conn.execute(
            "SELECT EXISTS (SELECT 1 FROM pg_attribute"
            " WHERE attrelid = to_regclass('ci.audit_events') AND attname = 'request'"
            " AND NOT attisdropped) AS ok"
        ).fetchone()
        _ready = bool(row and row["ok"])
    return _ready


def readable(conn: Connection) -> bool:
    """Whether this (operator) connection may read the log: migration 0044."""
    row = conn.execute(
        "SELECT coalesce(has_table_privilege(to_regclass('ci.audit_events')::oid, 'SELECT'),"
        " false) AND EXISTS (SELECT 1 FROM pg_attribute"
        " WHERE attrelid = to_regclass('ci.audit_events') AND attname = 'request'"
        " AND NOT attisdropped) AS ok"
    ).fetchone()
    return bool(row and row["ok"])


# The address a person signed in with, from their newest row that has one: rows
# written before migration 0044 carry only the Entra object id.
_ADDRESS = """(SELECT n.actor_address FROM audit_events n
     WHERE n.actor_id = {id} AND n.actor_address IS NOT NULL
     ORDER BY n.occurred_at DESC LIMIT 1)"""
# How many emails (or knowledge entries, action items) the call returned.
_RETURNED = """(SELECT coalesce(sum(jsonb_array_length(v.value)), 0)::int
     FROM jsonb_each(e.details) v
     WHERE jsonb_typeof(v.value) = 'array' AND v.key LIKE '%%\\_ids')"""


# The entry point (console, tool or link) is independent of the communication
# provider. Older untagged multi-source actions must not be reported as mail.
_PROVIDERS = """CASE
 WHEN jsonb_array_length(e.details->'providers')>0 THEN e.details->'providers'
 WHEN e.request->'args'->>'source' IN ('teams','dialpad','fireflies','email')
    THEN jsonb_build_array(e.request->'args'->>'source')
 WHEN e.action='read_meeting' THEN '["fireflies"]'::jsonb
 WHEN e.action IN ('read_transcript','export_transcript','summarize_call') THEN '["dialpad"]'::jsonb
 WHEN e.action IN ('read_conversation','search_conversations','conversation_risks',
     'list_project_signals','mcp_denied','activity_records','list_conversation_files',
     'thread_analytics','search_thread','browse_thread_files',
     'file_link_download','get_attachment') OR left(e.action,7)='shared_' THEN '[]'::jsonb
 ELSE '["email"]'::jsonb END"""


def events(
    conn: Connection,
    *,
    person: str | None = None,
    action: str | None = None,
    source: str | None = None,
    provider: str | None = None,
    since: Any = None,
    until: Any = None,
    words: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> dict[str, Any]:
    """Retrieval calls, newest first. ``person`` is an Entra object id as
    ``people`` returns it; ``source`` may be ``unknown`` (rows without one);
    ``words`` matches what was asked (kept requests only)."""
    limit, offset = max(1, min(limit, 200)), max(0, offset)
    rows = conn.execute(
        "SELECT e.id, e.occurred_at, e.actor_id, e.action, e.source, e.request,"  # noqa: S608 - constants; values are bound
        f" {_ADDRESS.format(id='e.actor_id')} AS address, {_RETURNED} AS returned,"
        f" ({_PROVIDERS}) AS providers, e.details->>'found' AS found,"
        " coalesce((e.details->>'count')::integer,0) AS total,"
        " jsonb_array_length(coalesce(e.details->'result_ids', '[]'::jsonb)) AS emails"
        " FROM audit_events e WHERE e.actor_type = 'user'"
        f" AND (%(provider)s::text IS NULL OR ({_PROVIDERS}) ? %(provider)s::text)"
        " AND (%(person)s::text IS NULL OR e.actor_id = %(person)s)"
        " AND (%(action)s::text IS NULL OR e.action = %(action)s)"
        " AND (%(source)s::text IS NULL OR e.source = %(source)s"
        "      OR (%(source)s = 'unknown' AND e.source IS NULL))"
        " AND (%(since)s::timestamptz IS NULL OR e.occurred_at >= %(since)s)"
        " AND (%(until)s::timestamptz IS NULL OR e.occurred_at < %(until)s)"
        " AND (%(words)s::text IS NULL"
        "      OR strpos(lower(e.request::text), lower(%(words)s)) > 0)"
        " ORDER BY e.occurred_at DESC, e.id DESC LIMIT %(limit)s OFFSET %(offset)s",
        {
            "person": person or None,
            "provider": provider or None,
            "action": action or None,
            "source": source or None,
            "since": since,
            "until": until,
            "words": words or None,
            "limit": limit + 1,
            "offset": offset,
        },
    ).fetchall()
    return {"events": [dict(r) for r in rows[:limit]], "has_more": len(rows) > limit}


def people(conn: Connection, days: int = 90) -> list[dict[str, Any]]:
    """Who made retrieval calls in the last ``days`` days, with counts."""
    rows = conn.execute(
        "SELECT a.actor_id, a.calls, a.searches, a.opened, a.last_at,"  # noqa: S608 - constants; values are bound
        f" {_ADDRESS.format(id='a.actor_id')} AS address FROM ("
        "  SELECT actor_id, count(*) AS calls, max(occurred_at) AS last_at,"
        "         count(*) FILTER (WHERE action IN ('search','search_conversations',"
        "          'search_thread')) AS searches,"
        "         count(*) FILTER (WHERE action IN ('get_email','read_conversation',"
        "          'get_thread','read_transcript','get_attachment')) AS opened"
        "  FROM audit_events WHERE actor_type = 'user'"
        "    AND occurred_at >= now() - make_interval(days => %s)"
        "  GROUP BY actor_id) a ORDER BY a.last_at DESC",
        (max(1, days),),
    ).fetchall()
    return [dict(r) for r in rows]


def actions(conn: Connection, days: int = 90) -> list[str]:
    rows = conn.execute(
        "SELECT DISTINCT action FROM audit_events WHERE actor_type = 'user'"
        " AND occurred_at >= now() - make_interval(days => %s) ORDER BY 1",
        (max(1, days),),
    ).fetchall()
    return [str(r["action"]) for r in rows]


def event_email_ids(conn: Connection, event_id: int) -> list[str] | None:
    """The email ids one retrieval call returned, or None for no such call."""
    row = conn.execute(
        "SELECT coalesce(details->'result_ids', '[]'::jsonb) AS ids FROM audit_events"
        " WHERE id = %s AND actor_type = 'user'",
        (event_id,),
    ).fetchone()
    return None if row is None else [str(i) for i in row["ids"]]


def direct_grants(conn: Connection) -> list[dict[str, Any]]:
    """People given reading access by a row in ``access_grants`` rather than an
    Entra app role (``ci grant add``): they read every enrolled mailbox and are
    in no Entra list. The address is known once the person has made a call."""
    address = _ADDRESS.format(id="g.principal_id") if readable(conn) else "NULL::text"
    rows = conn.execute(
        "SELECT g.id::text AS id, g.principal_id, g.granted_by, g.valid_from,"  # noqa: S608 - constants; values are bound
        f" g.valid_to, c.corpus_key, {address} AS address"
        " FROM access_grants g JOIN corpora c ON c.id = g.corpus_id"
        " WHERE g.principal_type = 'entra_user' AND g.revoked_at IS NULL"
        "   AND (g.valid_to IS NULL OR g.valid_to > now())"
        " ORDER BY g.valid_from"
    ).fetchall()
    return [dict(r) for r in rows]
