"""Read the shared console sections from published, authorized records only."""

# ruff: noqa: S608 -- interpolated fragments are constant SQL, values are parameters.
from datetime import UTC, datetime, timedelta
from typing import Any

from ci_core.db import Connection
from ci_retrieval import conversations, search
from ci_retrieval.identity import Principal

_MAIL = (
    """SELECT 'email' AS provider,'email' AS kind,m.communication_id AS id,m.occurred_at,
    m.title,m.sender,m.summary,m.risk_text,m.yes_labels AS labels,m.uncertain_labels AS uncertain,
    m.properties,m.entities,m.attachments AS files,m.action_text,m.action_for,m.due_text
    FROM """
    + search._WINDOW
    + " m WHERE "
    + search._EMAIL_AUTH.format(a="m")
)

# Collapse owner copies only within the reader's permission boundary. Preserve
# distinct decisions if the owners have different notes or follow-ups.
_OTHER = (
    """(SELECT DISTINCT ON (c.connection_id, coalesce(c.meeting_key,c.id::text),
        cl.yes_labels,cl.action_text,cl.risk_text) c.provider,c.kind,c.id,c.occurred_at,
    coalesce(nullif(c.details->>'room',''),c.title) AS title,
    coalesce(nullif(c.details->'sender'->>'name',''),c.details->'sender'->>'address') AS sender,
    cl.summary,cl.risk_text,cl.yes_labels AS labels,cl.uncertain_labels AS uncertain,
    cl.properties,cl.entities,coalesce(jsonb_array_length(c.details->'files'),0)
        + CASE WHEN t.name IS NOT NULL THEN 1 ELSE 0 END AS files,
    cl.action_text,cl.action_for,cl.due_text
    FROM published_conversations c LEFT JOIN transcripts t ON t.communication_id=c.id
    LEFT JOIN LATERAL (
      SELECT * FROM published_classifications WHERE communication_id=c.id OFFSET 0
    ) cl ON c.occurred_at>=c.activated_at
    WHERE c.occurred_at>=%(since)s AND """
    + conversations._ALLOWED
    + """ ORDER BY c.connection_id, coalesce(c.meeting_key,c.id::text),
          cl.yes_labels,cl.action_text,cl.risk_text,c.id)"""
)

_FILES = """SELECT 'email' AS provider,'email' AS kind,f.communication_id::text AS communication_id,
    f.occurred_at,f.name,f.title,f.sender FROM published_files(%(since)s,NULL,NULL) f
    WHERE """ + search._AUTH.format(a="f")

_SENT = (
    """SELECT c.provider,c.kind,c.id::text AS communication_id,c.occurred_at,n.name,
    coalesce(c.details->>'room',c.title) AS title,
    coalesce(nullif(c.details->'sender'->>'name',''),c.details->'sender'->>'address') AS sender
    FROM published_conversations c LEFT JOIN transcripts t ON t.communication_id=c.id
    CROSS JOIN LATERAL (
        SELECT jsonb_array_elements_text(c.details->'files') AS name
        UNION ALL SELECT t.name WHERE t.name IS NOT NULL
    ) n WHERE c.occurred_at>=%(since)s AND """
    + conversations._ALLOWED
)


# Match the all-people action queue, including its bulk and automated sender exclusions.
# Both reports and the action list must count the same authorized records.
_ACTION = """labels && %(action_labels)s::text[]
    AND NOT (labels || uncertain) && %(bulk)s::text[]
    AND (sender IS NULL OR sender !~ %(automated)s)"""


def collection(
    conn: Connection,
    caller: Principal,
    section: str,
    source: str,
    days: int,
    query: str,
    offset: int,
    limit: int,
) -> dict[str, Any]:
    sections = {"files", "knowledge", "reports", "risks", "review", "actionable"}
    if section not in sections or source not in {
        "all",
        "email",
        "teams",
        "dialpad",
        "fireflies",
    }:
        raise ValueError("Unknown source or section")
    if caller.risk_only:
        return {"rows": [], "more": False}
    auth = search.authorize(conn, caller)
    args = search._params(auth, search.Filters(since=datetime.now(UTC) - timedelta(days=days)))
    args.update(search.NO_SOURCE)
    args.update(search.action_rule_params(None))
    args.update(conversations.params(conn, caller, None if source == "all" else source))
    args.update(offset=offset, limit=limit + 1, term=query.strip().lower())
    branches = []
    if source in {"email", "all"} and not auth.empty:
        branches.append(_FILES if section == "files" else _MAIL)
    if source != "email" and auth.policy:
        branches.append(_SENT if section == "files" else _OTHER)
    if not branches:
        return {"rows": [], "more": False}
    base = (
        """WITH transcripts AS MATERIALIZED (
       SELECT communication_id,name FROM published_conversation_files
       WHERE kind='transcript' AND file_id IS NOT NULL
    ),permitted AS MATERIALIZED ("""
        + " UNION ALL ".join(branches)
        + ") "
    )
    if section == "reports":
        sql = f"""SELECT provider,kind,count(*) AS records,max(occurred_at) AS latest,
             count(labels) AS classified,count(*) FILTER(WHERE 'project_risk'=ANY(labels)) AS risks,
             count(*) FILTER(WHERE {_ACTION}) AS actions,
             sum(files) AS files FROM permitted GROUP BY provider,kind ORDER BY provider,kind"""
    elif section == "actionable":
        sql = f"""SELECT provider,kind,id::text AS communication_id,occurred_at,title,sender,
            summary,action_text,action_for,due_text,labels FROM permitted WHERE {_ACTION}
            AND strpos(lower(concat_ws(' ',sender,title,summary,action_text,due_text,
                array_to_string(action_for,' '))),%(term)s)>0
            ORDER BY occurred_at DESC,id"""
    elif section == "files":
        sql = """SELECT * FROM permitted
            WHERE strpos(lower(concat_ws(' ',name,sender,title)),%(term)s)>0
            ORDER BY occurred_at DESC,communication_id,name"""
    elif section == "knowledge":
        # Participant names and meeting titles are evidence, not inferred facts.
        sql = """, mentions AS (
          SELECT provider,id,occurred_at,'Property' category,unnest(properties) AS name
            FROM permitted
          UNION ALL SELECT provider,id,occurred_at,'Organization',unnest(entities) FROM permitted
          UNION ALL SELECT provider,id,occurred_at,'Sender',sender FROM permitted
          UNION ALL SELECT provider,id,occurred_at,'Meeting',title FROM permitted
            WHERE kind='meeting'
          UNION ALL SELECT provider,id,occurred_at,'Participant',p.email_normalized
            FROM permitted m CROSS JOIN LATERAL (
              SELECT email_normalized FROM published_participants WHERE communication_id=m.id
              OFFSET 0
            ) p
            WHERE m.provider<>'email'
        ) SELECT category,name,count(DISTINCT id) AS mentions,
            array_agg(DISTINCT provider) AS sources,max(occurred_at) AS latest,
            (array_agg(id::text ORDER BY occurred_at DESC,id))[1] AS communication_id,
            (array_agg(provider ORDER BY occurred_at DESC,id))[1] AS provider
        FROM mentions WHERE nullif(trim(name),'') IS NOT NULL AND strpos(lower(name),%(term)s)>0
        GROUP BY category,name ORDER BY mentions DESC,latest DESC,category,name"""
    else:
        sql = """SELECT provider,kind,id::text AS communication_id,occurred_at,title,sender,
            summary,risk_text,labels,uncertain,properties FROM permitted
            WHERE labels IS NOT NULL AND strpos(lower(concat_ws(' ',sender,title,summary,risk_text,
            array_to_string(properties,' '),array_to_string(labels,' '))),%(term)s)>0 """
        if section == "risks":
            sql += "AND 'project_risk'=ANY(labels) "
        sql += "ORDER BY occurred_at DESC,id"
    rows = conn.execute(base + sql + " LIMIT %(limit)s OFFSET %(offset)s", args).fetchall()
    search._audit(
        conn,
        caller,
        "shared_" + section,
        {
            "count": min(limit, len(rows)),
            "source": source,
            "providers": sorted(
                {s for r in rows[:limit] for s in (r.get("sources") or [r["provider"]])}
            ),
            "result_ids": list(
                dict.fromkeys(
                    r["communication_id"] for r in rows[:limit] if r.get("communication_id")
                )
            ),
        },
    )
    conn.commit()
    return {"rows": rows[:limit], "more": len(rows) > limit}


def reviewable(conn: Connection, caller: Principal, ident: str) -> bool:
    if caller.risk_only:
        return False
    args = conversations.params(conn, caller)
    args["id"] = ident
    return bool(
        conn.execute(
            """SELECT 1 FROM published_conversations c
        JOIN published_classifications cl ON cl.communication_id=c.id
        WHERE c.id=%(id)s AND c.occurred_at>=c.activated_at
        AND c.provider IN ('teams','dialpad','fireflies')
        AND """
            + conversations._ALLOWED,
            args,
        ).fetchone()
    )
