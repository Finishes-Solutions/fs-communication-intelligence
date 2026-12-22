"""Teams, Dialpad and Fireflies records for the lists, counts and profiles that also
cover email.

One authorized read (``records``) feeds action items, project risks and
statistics; ``files`` and ``mentions`` do the same for attachments and names.
Access is ``conversations._ALLOWED``, the predicate every other conversation
read uses: the reader's source rules, then the MCP limits of the tool that asked.
A reader without source rules (email access only) gets nothing from here.

Records from before a source was switched on are searchable but were never
classified, so they have no action, risk, property or company names. They count
in totals, match people and are found by their words, and never appear as an
action item or a risk (``CLASSIFIED_NOTE`` says so to agents).
"""

# ruff: noqa: S608 -- interpolated fragments are constant SQL, values are parameters.
from __future__ import annotations

import re
from collections.abc import Sequence
from datetime import datetime
from typing import Any

from ci_core.db import Connection
from ci_retrieval import conversations, search
from ci_retrieval.identity import Principal

CONVERSATION_SOURCES = ("teams", "dialpad", "fireflies")
SOURCES = ("all", "email", *CONVERSATION_SOURCES)
CLASSIFIED_NOTE = (
    "Teams, Dialpad and Fireflies records from before each source was switched on are"
    " searchable (search_communications) but were not checked for action items, risks,"
    " properties or companies, so they are not in this answer. Their action items have no"
    " automatic resolution check and their risks no impact or likelihood rating."
)


def check(source: str) -> str:
    source = source.strip().lower()
    if source not in SOURCES:
        raise ValueError(f"source must be one of {', '.join(SOURCES)}")
    return source


def has_email(source: str) -> bool:
    return source in ("all", "email")


def has_conversations(source: str) -> bool:
    return source != "email"


def _params(
    conn: Connection, caller: Principal, source: str, risks: bool = False
) -> dict[str, Any] | None:
    """The access parameters, or None when this reader has no conversation rules."""
    if source == "email":
        return None
    args = conversations.params(conn, caller, None if source == "all" else source, risks=risks)
    return args if args["rules"] else None


# Dates and access first, on the publication view alone. The classification is
# looked up per kept row (LATERAL ... OFFSET 0): joined directly, PostgreSQL read
# the classification of every email to find a few conversations (2026-12-22: over
# 90 s instead of about 2 s).
_PERMITTED = (
    """permitted AS MATERIALIZED (
      SELECT c.id,c.provider,c.kind,c.occurred_at,c.activated_at,c.connection_id,c.meeting_key,
        c.title,c.details,c.active_version_id
      FROM published_conversations c
      WHERE (%(since)s::timestamptz IS NULL OR c.occurred_at>=%(since)s)
        AND (%(until)s::timestamptz IS NULL OR c.occurred_at<%(until)s)
        AND (NOT %(live)s OR c.occurred_at>=c.activated_at)
        AND """
    + conversations._ALLOWED
    + ")"
)
_CLASSIFIED = """LEFT JOIN LATERAL (
      SELECT * FROM published_classifications WHERE communication_id=c.id OFFSET 0
    ) cl ON c.occurred_at>=c.activated_at"""


def subject(row: dict[str, Any]) -> str | None:
    """A chat or line is known by its room; a meeting by its title."""
    room = (row["details"] or {}).get("room") if row["kind"] != "meeting" else None
    name: str | None = room or row["title"]
    return name


def _sender(row: dict[str, Any]) -> tuple[str | None, str | None]:
    who = (row["details"] or {}).get("sender") or {}
    return (who.get("address") or None, who.get("name") or None)


def records(
    conn: Connection,
    caller: Principal,
    source: str = "all",
    *,
    since: datetime | None = None,
    until: datetime | None = None,
    labels: Sequence[str] | None = None,
    label: str | None = None,
    sender: str | None = None,
    property: str | None = None,
    entity: str | None = None,
    actions: bool = False,
    people: list[str] | None = None,
    risks: bool = False,
) -> list[dict[str, Any]]:
    """Authorized records of a period, newest first, with the columns the email rows
    of ``reports`` have. ``labels`` keeps records with one of them as yes;
    ``actions`` applies the email action rule (no bulk, no automated sender) and
    ``people`` keeps the items that name one of those addresses. ``risks``: also
    records the reader may see for their risks only; the caller must then cut the
    fields. Copies of one meeting from several accounts are collapsed after the
    access check, unless their notes led to different answers (same ``unit``)."""
    args = _params(conn, caller, source, risks)
    if args is None:
        return []
    classified = bool(labels or label or property or entity or actions)
    args |= search.action_rule_params(people) | {
        "since": since,
        "until": until,
        "live": classified,
        "labels": list(labels) if labels else None,
        "label": label,
        "sender": (sender or "").strip().lower() or None,
        "property": search._like(property),
        "entity": search._like(entity),
    }
    where = ["true"]
    if labels:
        where.append("cl.yes_labels && %(labels)s::text[]")
    if label:
        where.append("%(label)s=ANY(cl.yes_labels)")
    if sender:
        where.append(
            "%(sender)s IN (lower(c.details->'sender'->>'address'),"
            "lower(c.details->'sender'->>'name'))"
        )
    for name, column, kind in (
        (property, "cl.properties", "property"),
        (entity, "cl.entities", "organization"),
    ):
        if name and name.strip():
            key = "property" if kind == "property" else "entity"
            where.append(
                f"EXISTS (SELECT 1 FROM unnest({search.matched_names(column, kind)}) x(name)"
                f" WHERE x.name ILIKE '%%'||%({key})s||'%%')"
            )
    if actions:
        where.append(
            """cl.yes_labels && %(action_labels)s::text[]
            AND NOT (cl.yes_labels || cl.uncertain_labels) && %(bulk)s::text[]
            AND coalesce(c.details->'sender'->>'address','') !~ %(automated)s
            AND NOT coalesce(lower(c.details->'sender'->>'address')=ANY(%(people)s::text[]),false)
            AND (%(people)s::text[] IS NULL OR cl.action_for && %(people)s::text[])"""
        )
    rows = conn.execute(
        f"""WITH {_PERMITTED}, kept AS (
          SELECT DISTINCT ON (c.connection_id,coalesce(c.meeting_key,c.id::text),
              cl.yes_labels,cl.action_text,cl.risk_text)
            c.id::text AS communication_id,c.provider,c.kind,c.occurred_at,c.title,c.details,
            c.connection_id::text||':'||coalesce(c.meeting_key,c.id::text) AS unit,
            cl.communication_id IS NOT NULL AS classified,
            coalesce(cl.yes_labels,'{{}}') AS yes_labels,
            coalesce(cl.uncertain_labels,'{{}}') AS uncertain_labels,cl.disposition,cl.summary,
            cl.action_text,coalesce(cl.action_for,'{{}}') AS action_for,cl.due_text,cl.risk_text,
            coalesce(cl.properties,'{{}}') AS properties,coalesce(cl.entities,'{{}}') AS entities
          FROM permitted c {_CLASSIFIED}
          WHERE {" AND ".join(where)}
          ORDER BY c.connection_id,coalesce(c.meeting_key,c.id::text),
              cl.yes_labels,cl.action_text,cl.risk_text,c.id)
        SELECT * FROM kept ORDER BY occurred_at DESC,communication_id""",
        args,
    ).fetchall()
    out = []
    for r in rows:
        row = dict(r)
        row["title"] = subject(row)
        row["sender"], row["sender_name"] = _sender(row)
        details = row.pop("details") or {}
        row |= {
            "attachments": len(details.get("files") or []),
            # A Teams link opens only for people in that chat.
            "source_url": details.get("link"),
            "mailbox_address": None,
            "direction": details.get("direction"),
            "risk_impact": None,
            "risk_likelihood": None,
            "risk_reason": None,
        }
        out.append(row)
    return out


def item(r: dict[str, Any]) -> dict[str, Any]:
    """A record as a list entry, with the keys the email entries have."""
    return {
        "communication_id": r["communication_id"],
        "source": r["provider"],
        "kind": r["kind"],
        "subject": r["title"],
        "sender": r["sender"],
        "sender_name": r["sender_name"],
        "received_at": r["occurred_at"].isoformat(),
        "teams_link": r["source_url"],
        "labels": list(r["yes_labels"]),
        "review_flag": r["disposition"] == "review",
        "summary_ai": r["summary"],
        "action_ai": r["action_text"],
        "action_for_ai": list(r["action_for"]),
        "due_ai": r["due_text"],
        "risk_ai": r["risk_text"],
        "properties_ai": list(r["properties"]),
        "entities_ai": list(r["entities"]),
    }


def merge(
    mail: list[dict[str, Any]], other: list[dict[str, Any]], limit: int
) -> list[dict[str, Any]]:
    """Newest first across sources; email entries are marked as such."""
    both = [{"source": "email"} | m for m in mail] + other
    both.sort(key=lambda i: datetime.fromisoformat(i["received_at"]), reverse=True)
    return both[:limit]


def files(
    conn: Connection,
    caller: Principal,
    source: str = "all",
    *,
    since: datetime | None = None,
    until: datetime | None = None,
    query: str | None = None,
    contains: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    """Files sent in chats and texts and stored transcripts, newest first, one row per
    file. Matched by name, room, sender or the AI's project and company names: the
    text inside these files is not indexed. A file without a stored copy is listed
    with ``file_id`` None."""
    args = _params(conn, caller, source)
    wanted = {k: v.strip() for k, v in (contains or {}).items() if v and v.strip()}
    if args is None or "mailbox" in wanted:
        return []
    args |= {"since": since, "until": until, "live": False, "q": search._like(query)}
    names = {
        "project": "EXISTS (SELECT 1 FROM unnest("
        + search.matched_names("cl.properties", "property")
        + ") x(v) WHERE x.v ILIKE {p})",
        "entity": "EXISTS (SELECT 1 FROM unnest("
        + search.matched_names("cl.entities", "organization")
        + ") x(v) WHERE x.v ILIKE {p})",
        "sender": "concat_ws(' ',c.details->'sender'->>'name',c.details->'sender'->>'address')"
        " ILIKE {p}",
        "company": "split_part(c.details->'sender'->>'address','@',2) ILIKE {p}",
        "type": "lower(substring(n.name FROM '[.]([^.]+)$')) ILIKE {p}",
    }
    where = [
        "(%(q)s::text IS NULL OR concat_ws(' ',n.name,c.title,c.details->>'room',"
        "c.details->'sender'->>'name',c.details->'sender'->>'address') ILIKE '%%'||%(q)s||'%%')"
    ]
    for key, value in wanted.items():
        where.append(names[key].format(p=f"'%%'||%(c_{key})s||'%%'"))
        args["c_" + key] = search._like(value)
    rows = conn.execute(
        f"""WITH {_PERMITTED}, stored AS MATERIALIZED (
          SELECT active_version_id,name,kind,file_id,content_type,size_bytes,failure
          FROM published_conversation_files
        ), named AS (
          SELECT p.id,x.name,s.file_id,s.content_type,s.size_bytes,s.failure
          FROM permitted p CROSS JOIN LATERAL
            jsonb_array_elements_text(coalesce(p.details->'files','[]')) x(name)
          LEFT JOIN stored s ON s.active_version_id=p.active_version_id AND s.name=x.name
            AND s.kind<>'transcript'
          UNION ALL SELECT p.id,s.name,s.file_id,s.content_type,s.size_bytes,s.failure
          FROM permitted p JOIN stored s ON s.active_version_id=p.active_version_id
          WHERE s.kind='transcript' AND s.file_id IS NOT NULL
        ), kept AS (
          SELECT c.id::text AS communication_id,c.provider,c.kind,c.title,c.details,c.occurred_at,
            n.name,n.file_id,n.content_type,n.size_bytes,n.failure,
            coalesce(cl.properties,'{{}}') AS properties,coalesce(cl.entities,'{{}}') AS entities,
            coalesce(n.file_id,c.id::text||n.name) AS file_key
          FROM named n JOIN permitted c ON c.id=n.id {_CLASSIFIED}
          WHERE {" AND ".join(where)})
        SELECT * FROM (SELECT DISTINCT ON (file_key) *,
            count(*) OVER (PARTITION BY file_key) AS messages
          FROM kept ORDER BY file_key,occurred_at DESC,communication_id) f
        ORDER BY occurred_at DESC,file_key""",
        args,
    ).fetchall()
    return [
        {
            "source": r["provider"],
            "kind": r["kind"],
            "name": r["name"],
            "content_type": r["content_type"],
            "size_bytes": int(r["size_bytes"] or 0),
            "file_id": r["file_id"],
            "stored": r["file_id"] is not None,
            "messages": int(r["messages"]),
            "communication_id": r["communication_id"],
            "subject": subject(r),
            "sender": _sender(r)[0],
            "sender_name": _sender(r)[1],
            "received_at": r["occurred_at"].isoformat(),
            "properties_ai": list(r["properties"]),
            "entities_ai": list(r["entities"]),
        }
        for r in rows
    ]


# People are the sender and recipients of the record, by name and address (an
# email address or a phone number). Only the names the AI found are properties
# and companies; a meeting is its title.
_NAMED = """named AS (
      SELECT c.id,'property' AS kind,x.name,NULL::text AS address
        FROM classified c CROSS JOIN LATERAL unnest({properties}) x(name)
      UNION ALL SELECT c.id,'organization',x.name,NULL
        FROM classified c CROSS JOIN LATERAL unnest({entities}) x(name)
      UNION ALL SELECT c.id,'meeting',c.title,NULL FROM permitted c WHERE c.kind='meeting'
      UNION ALL SELECT c.id,'person',nullif(trim(p->>'name'),''),lower(nullif(p->>'address',''))
        FROM permitted c CROSS JOIN LATERAL jsonb_array_elements(
          jsonb_build_array(coalesce(c.details->'sender','{{}}'))
          || coalesce(c.details->'recipients','[]')) p
        WHERE p->>'address' IS NOT NULL OR p->>'name' IS NOT NULL
    )"""


def _named() -> str:
    return f"""classified AS (
      SELECT c.id,cl.properties,cl.entities FROM permitted c {_CLASSIFIED}
      WHERE cl.communication_id IS NOT NULL
    ), """ + _NAMED.format(
        properties=search.shown_names("c.properties", "property"),
        entities=search.shown_names("c.entities", "organization"),
    )


def names(
    conn: Connection,
    caller: Principal,
    source: str = "all",
    *,
    query: str | None = None,
    kind: str | None = None,
    since: datetime | None = None,
    limit: int = 10,
) -> list[dict[str, Any]]:
    """People, properties, companies and meetings in the authorized conversations whose
    name or address contains ``query``, most records first."""
    args = _params(conn, caller, source)
    if args is None or kind == "term":
        return []
    args |= {
        "since": since,
        "until": None,
        "live": False,
        "q": search._like(query),
        "named": kind,
        "limit": limit,
    }
    rows = conn.execute(
        f"""WITH {_PERMITTED}, {_named()}
        SELECT n.kind,(array_agg(n.name ORDER BY c.occurred_at DESC)
                FILTER (WHERE n.name IS NOT NULL))[1] AS name,
            max(n.address) AS address,
            count(DISTINCT c.connection_id::text||coalesce(c.meeting_key,c.id::text)) AS records,
            array_agg(DISTINCT c.provider) AS sources,min(c.occurred_at) AS first_seen,
            max(c.occurred_at) AS last_seen,
            (array_agg(c.id::text ORDER BY c.occurred_at DESC,c.id))[1] AS latest
        FROM named n JOIN permitted c ON c.id=n.id
        WHERE (%(named)s::text IS NULL OR n.kind=%(named)s)
        GROUP BY n.kind,coalesce(n.address,lower(trim(n.name)))
        HAVING %(q)s::text IS NULL OR max(n.address) ILIKE '%%'||%(q)s||'%%'
            OR bool_or(n.name ILIKE '%%'||%(q)s||'%%')
        ORDER BY records DESC,last_seen DESC,name LIMIT %(limit)s""",
        args,
    ).fetchall()
    return [
        {
            "kind": r["kind"],
            "name": r["name"] or r["address"],
            "address": r["address"],
            "records": int(r["records"]),
            "sources": sorted(r["sources"]),
            "first_seen": r["first_seen"].isoformat(),
            "last_seen": r["last_seen"].isoformat(),
            "communication_id": r["latest"],
        }
        for r in rows
        if r["name"] or r["address"]
    ]


def activity(
    conn: Connection,
    caller: Principal,
    known: Sequence[str],
    source: str = "all",
    *,
    kind: str | None = None,
    recent: int = 10,
) -> dict[str, Any] | None:
    """What the authorized conversations hold about one entry, by any of its names and
    addresses: records naming it exactly (``named``) and, except for people, records
    whose words contain one of the names (``mentioned``, history included)."""
    args = _params(conn, caller, source)
    terms = sorted({k.strip().casefold() for k in known if k and k.strip()})[:20]
    if args is None or not terms:
        return None
    # A short name ("PNS", "Lot") would match unrelated words.
    phrases = [t for t in terms if len(re.sub(r"\W", "", t)) >= 5 and "@" not in t]
    args |= {
        "since": None,
        "until": None,
        "live": False,
        "terms": terms,
        "named": kind,
        "phrases": phrases if kind != "person" else [],
        "recent": max(1, min(recent, 50)),
        "action_labels": list(search.ACTION_LABELS),
    }
    rows = conn.execute(
        f"""WITH {_PERMITTED}, {_named()}, words AS (
          SELECT DISTINCT k.communication_id AS id FROM unnest(%(phrases)s::text[]) w(phrase)
          CROSS JOIN LATERAL (
            SELECT k.communication_id FROM permitted p CROSS JOIN LATERAL (
              SELECT communication_id,tsv FROM published_chunks
              WHERE communication_id=p.id AND chunk_kind IN
                ('chat_context','transcript_window','provider_summary') OFFSET 0
            ) k WHERE k.tsv @@ phraseto_tsquery('english',w.phrase)
          ) k
        ), hits AS (
          SELECT id,bool_or(exact) AS exact FROM (
            SELECT id,true AS exact FROM named
            WHERE (%(named)s::text IS NULL OR kind=%(named)s)
              AND (lower(trim(name))=ANY(%(terms)s) OR address=ANY(%(terms)s))
            UNION ALL SELECT id,false FROM words) h GROUP BY id
        ), found AS (
          SELECT DISTINCT ON (c.connection_id,coalesce(c.meeting_key,c.id::text))
            c.id::text AS communication_id,c.provider,c.kind,c.title,c.details,c.occurred_at,
            h.exact,cl.summary,cl.risk_text,cl.action_text,
            coalesce(cl.yes_labels,'{{}}') AS yes_labels
          FROM hits h JOIN permitted c ON c.id=h.id {_CLASSIFIED}
          ORDER BY c.connection_id,coalesce(c.meeting_key,c.id::text),h.exact DESC,c.id)
        SELECT f.*,count(*) OVER (PARTITION BY provider) AS in_source,
          count(*) FILTER (WHERE exact) OVER () AS named,
          count(*) OVER () AS total,
          count(*) FILTER (WHERE yes_labels && %(action_labels)s::text[]) OVER () AS actions,
          count(*) FILTER (WHERE 'project_risk'=ANY(yes_labels)) OVER () AS risks,
          min(occurred_at) OVER () AS first_seen,max(occurred_at) OVER () AS last_seen,
          row_number() OVER (ORDER BY occurred_at DESC,communication_id) AS n,
          row_number() OVER (PARTITION BY provider ORDER BY occurred_at DESC) AS p
        FROM found f ORDER BY n""",
        args,
    ).fetchall()
    if not rows:
        return None
    top = rows[0]
    return {
        "records": int(top["total"]),
        "named": int(top["named"]),
        "mentioned": int(top["total"] - top["named"]),
        "by_source": {r["provider"]: int(r["in_source"]) for r in rows if r["p"] == 1},
        "actions": int(top["actions"]),
        "risks": int(top["risks"]),
        "first_seen": top["first_seen"].isoformat(),
        "last_seen": top["last_seen"].isoformat(),
        "recent": [
            {
                "communication_id": r["communication_id"],
                "source": r["provider"],
                "kind": r["kind"],
                "subject": subject(r),
                "sender": _sender(r)[1] or _sender(r)[0],
                "received_at": r["occurred_at"].isoformat(),
                "summary_ai": r["summary"],
                "action_ai": r["action_text"],
                "risk_ai": r["risk_text"],
            }
            for r in rows[: args["recent"]]
        ],
    }
