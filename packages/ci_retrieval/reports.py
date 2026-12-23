"""Reports, risk analysis and the label-review queue, over published email.

Same rules as ``search``: runs as ``ci_search`` against the ``published_*``
views, the caller's grants are applied in SQL before anything else, caller
filters only narrow, copies of one message are collapsed after authorization,
and every call is audited (ids and counts, never text). Rows carry metadata
and AI proposals only: subject, sender, mailbox, date, labels, summary, action
and risk text. Email bodies and attachment text are never part of a report.
"""

from __future__ import annotations

import math
from datetime import UTC, date, datetime, timedelta
from typing import Any, Literal
from zoneinfo import ZoneInfo

from ci_core.db import Connection
from ci_retrieval import sources
from ci_retrieval.identity import Principal
from ci_retrieval.search import (
    _AUTH,
    _EMAIL_AUTH,
    _PUBLISHED,
    ACTION_LABELS,
    ACTION_RULE_WHERE,
    NO_FILTERS,
    NO_SOURCE,
    RISK_LABELS,
    ROUTED_WHERE,
    Filters,
    _audit,
    _params,
    _row_filters,
    _scope,
    action_rule_params,
    apply_shown_names,
    as_views,
    authorize,
    fast_reads,
    name_merges,
    outlook_links,
    person_profile,
    rows_source,
    sender_from_views,
    shown_name_map,
    shown_names,
)

Dataset = Literal["messages", "actions", "risks"]
DATASETS: tuple[Dataset, ...] = ("messages", "actions", "risks")
GROUPS = (
    "mailbox",
    "sender",
    "sender_domain",
    "label",
    "property",
    "entity",
    "day",
    "week",
    "month",
)
REVIEW_MODES = ("random", "uncertain", "label")
MAX_ROWS = 5000
CATEGORY_PREFIX = "cat_"
CO_SIGNALS = ("urgent", "approval_required", "action_required", "invoice_receipt")
RATING_LEVELS = ("low", "medium", "high")
UNRATED = "unrated"

_RISK_WHERE = "AND cl.yes_labels && %(risk_labels)s::text[]"


def _messages(extra_where: str, keep_copies: bool = False, ratings: bool = False) -> str:
    """Authorized, filtered messages; one row per message unless ``keep_copies``.

    ``ratings``: join the AI risk ratings (migration 0017); without it the rating
    columns are NULL."""
    copy = ", pc.id" if keep_copies else ""
    if ratings:
        rated = (
            "rr.impact AS risk_impact, rr.likelihood AS risk_likelihood, rr.reason AS risk_reason"
        )
        rating_join = "LEFT JOIN published_risk_ratings rr ON rr.communication_id = pc.id"
    else:
        rated = (
            "NULL::text AS risk_impact, NULL::text AS risk_likelihood, NULL::text AS risk_reason"
        )
        rating_join = ""
    return f"""
        SELECT DISTINCT ON (coalesce(e.internet_message_id, pc.id::text),
                            coalesce(e.content_fingerprint, ''){copy})
               pc.id::text AS communication_id, pc.title, pc.occurred_at, pc.source_url,
               e.mailbox_address, e.direction,
               (SELECT p.email_normalized FROM published_participants p
                 WHERE p.communication_id = pc.id AND p.role = 'from' LIMIT 1) AS sender,
               coalesce(cl.yes_labels, '{{}}') AS yes_labels,
               coalesce(cl.uncertain_labels, '{{}}') AS uncertain_labels,
               cl.disposition, cl.summary, cl.action_text,
               coalesce(cl.action_for, '{{}}') AS action_for, cl.due_text, cl.risk_text,
               coalesce(cl.properties, '{{}}') AS properties,
               coalesce(cl.entities, '{{}}') AS entities,
               (SELECT count(*) FROM published_email_attachments a
                 WHERE a.communication_id = pc.id
                   AND a.extraction_status <> 'skipped') AS attachments,
               {rated}
        FROM {_PUBLISHED} pc
        JOIN published_email_messages e ON e.communication_id = pc.id
        LEFT JOIN published_classifications cl ON cl.communication_id = pc.id
        {rating_join}
        WHERE {_scope("pc")} {extra_where}
        ORDER BY coalesce(e.internet_message_id, pc.id::text),
                 coalesce(e.content_fingerprint, ''){copy}, pc.occurred_at DESC, pc.id
    """  # noqa: S608 - fragments are constants; values are bound parameters


def _messages_fast(extra_where: str, source: str, keep_copies: bool = False) -> str:
    """``_messages`` on the set-based rows (migration 0031): the same emails and
    columns, read at once for the period instead of one view lookup per email.
    ``source`` is ``rows_source(...)``; its parameters are NO_SOURCE's."""
    copy = ", pc.communication_id" if keep_copies else ""
    return f"""
        SELECT DISTINCT ON (coalesce(pc.internet_message_id, pc.communication_id::text),
                            coalesce(pc.content_fingerprint, ''){copy})
               pc.communication_id::text AS communication_id, pc.title, pc.occurred_at,
               pc.source_url, pc.mailbox_address, pc.direction, pc.sender,
               pc.yes_labels, pc.uncertain_labels, pc.disposition, pc.summary,
               pc.action_text, coalesce(pc.action_for, '{{}}') AS action_for, pc.due_text,
               pc.risk_text, pc.properties, pc.entities, pc.attachments,
               NULL::text AS risk_impact, NULL::text AS risk_likelihood,
               NULL::text AS risk_reason
        FROM {as_views(source)}
        WHERE {_EMAIL_AUTH.format(a="pc")} {_row_filters("pc")} {extra_where}
        ORDER BY coalesce(pc.internet_message_id, pc.communication_id::text),
                 coalesce(pc.content_fingerprint, ''){copy}, pc.occurred_at DESC,
                 pc.communication_id
    """  # noqa: S608 - fragments are constants; values are bound parameters


def _report_messages(
    conn: Connection,
    dataset: str,
    where: str,
    profiled: bool,
    filters: Filters,
    keep_copies: bool = False,
) -> tuple[str, dict[str, Any]]:
    """The report's message query and its extra parameters: set-based once
    migration 0031 is applied (from the label index when the dataset or the
    filter names labels), else through the views."""
    if not fast_reads(conn):
        return _messages(sender_from_views(where), keep_copies), {}
    labels: list[str] | None = None
    if dataset == "risks":
        labels = list(RISK_LABELS)
    elif dataset == "actions" and not profiled:
        labels = list(ACTION_LABELS)  # the rule requires one of them
    elif filters.label:
        labels = [filters.label]
    return (
        _messages_fast(where, rows_source(labels, filters.since), keep_copies),
        NO_SOURCE | {"src_labels": labels},
    )


# published_tally (migration 0060): what each grouping needs beyond the date, the
# mailbox and the action and risk labels.
_TALLY_PARTS = {
    "sender": "sender",
    "sender_domain": "sender",
    "property": "properties",
    "entity": "entities",
}
_TALLY = (
    "published_tally(%(since)s::timestamptz, %(until)s::timestamptz, %(mailbox)s::text,"
    " %(sender)s::text, %(property)s::text, %(entity)s::text, %(tally_parts)s::text[],"
    " %(tally_labels)s::text[])"
)


def _tally(conn: Connection, group_by: str, filters: Filters) -> tuple[str, dict[str, Any]] | None:
    """The emails to count with only the columns ``report_groups`` reads, or None
    before migration 0060. The same emails and copies as ``_messages_fast``;
    identifiers are compared bytewise, which sorts three times faster."""
    row = conn.execute(
        "SELECT to_regprocedure('ci.published_tally(timestamptz, timestamptz, text, text,"
        " text, text, text[], text[])') IS NOT NULL AS ok"
    ).fetchone()
    if not (row and row["ok"]):
        return None
    # Collapsing the copies of two years sorts most of a million rows.
    conn.execute("SELECT set_config('work_mem', '64MB', true)")
    parts = {_TALLY_PARTS[group_by]} if group_by in _TALLY_PARTS else set()
    # The caller's filters are checked again on the rows, so they need their columns.
    parts |= {
        part
        for part, value in (
            ("sender", filters.sender),
            ("properties", filters.property),
            ("entities", filters.entity),
        )
        if value
    }
    copy = ", pc.communication_id" if group_by == "mailbox" else ""
    return (
        f"""
        SELECT DISTINCT ON (coalesce(pc.internet_message_id, pc.communication_id::text) COLLATE "C",
                            coalesce(pc.content_fingerprint, '') COLLATE "C"{copy})
               pc.occurred_at, pc.mailbox_address, pc.sender, pc.yes_labels, pc.disposition,
               pc.properties, pc.entities
        FROM {_TALLY} pc
        WHERE {_EMAIL_AUTH.format(a="pc")} {_row_filters("pc")}
        ORDER BY coalesce(pc.internet_message_id, pc.communication_id::text) COLLATE "C",
                 coalesce(pc.content_fingerprint, '') COLLATE "C"{copy}, pc.occurred_at DESC,
                 pc.communication_id""",  # noqa: S608 - fragments are constants
        {
            "tally_parts": sorted(parts),
            "tally_labels": None if group_by == "label" else [*ACTION_LABELS, *RISK_LABELS],
        },
    )


def _dataset_where(
    conn: Connection, dataset: str, person: str | None
) -> tuple[str, dict[str, Any]]:
    """Extra WHERE and parameters for a dataset.

    Action items follow ``list_actionable`` exactly: the person's step-2 check
    when they have a profile, otherwise the step-1 rule.
    """
    if dataset not in DATASETS:
        raise ValueError(f"dataset must be one of {', '.join(DATASETS)}")
    people = sorted({a.strip().lower() for a in (person or "").split(",") if a.strip()}) or None
    extra: dict[str, Any] = {"risk_labels": list(RISK_LABELS), "action_labels": list(ACTION_LABELS)}
    if dataset == "risks":
        return _RISK_WHERE, extra
    if dataset == "actions":
        profile = person_profile(conn, person)
        if profile is not None:
            return ROUTED_WHERE, extra | {"person_key": profile["key"], "decision": "yes"}
        return ACTION_RULE_WHERE, extra | action_rule_params(people)
    return "", extra


def _has_ratings(conn: Connection) -> bool:
    """True once migration 0017 (AI risk ratings) is applied."""
    row = conn.execute(
        "SELECT to_regclass('ci.published_risk_ratings') IS NOT NULL AS ok"
    ).fetchone()
    return bool(row and row["ok"])


def _row(r: dict[str, Any]) -> dict[str, Any]:
    row = {
        "communication_id": r["communication_id"],
        "received_at": r["occurred_at"].isoformat(),
        "mailbox": r["mailbox_address"],
        "direction": r["direction"],
        "sender": r["sender"],
        "subject": r["title"],
        "labels": list(r["yes_labels"]),
        "uncertain_labels": list(r["uncertain_labels"]),
        "review_flag": r["disposition"] == "review",
        "summary_ai": r["summary"],
        "action_ai": r["action_text"],
        "action_for_ai": list(r["action_for"]),
        "due_ai": r["due_text"],
        "risk_ai": r["risk_text"],
        "properties_ai": list(r["properties"]),
        "entities_ai": list(r["entities"]),
        "attachments": int(r["attachments"]),
        "web_link": r["source_url"],
    }
    if r.get("risk_impact"):
        row["risk_rating_ai"] = {
            "impact": r["risk_impact"],
            "likelihood": r["risk_likelihood"],
            "reason": r["risk_reason"],
        }
    if r.get("provider"):
        row |= {
            "source": r["provider"],
            "kind": r["kind"],
            "sender_name": r["sender_name"],
            "teams_link": row.pop("web_link"),
        }
    return row


def report_rows(
    conn: Connection,
    principal: Principal,
    dataset: str,
    filters: Filters = NO_FILTERS,
    *,
    person: str | None = None,
    limit: int = 200,
    action: str = "report_rows",
) -> dict[str, Any]:
    """Rows of a report, newest first, with the total before the limit."""
    limit = max(1, min(limit, MAX_ROWS))
    where, extra = _dataset_where(conn, dataset, person)
    auth = authorize(conn, principal)
    rows: list[dict[str, Any]] = []
    total = 0
    if not auth.empty:
        messages, source = _report_messages(conn, dataset, where, "person_key" in extra, filters)
        found = conn.execute(
            f"SELECT m.*, count(*) OVER () AS total FROM ({messages}) m"  # noqa: S608
            " ORDER BY m.occurred_at DESC, m.communication_id LIMIT %(limit)s",
            _params(auth, filters) | extra | source | {"limit": limit},
        ).fetchall()
        rows = [_row(r) for r in found]
        total = int(found[0]["total"]) if found else 0
        outlook_links(conn, principal, rows)
    _audit(
        conn,
        principal,
        action,
        {
            "dataset": dataset,
            "result_ids": [r["communication_id"] for r in rows],
            "total": total,
            "filters": sorted(k for k, v in filters.__dict__.items() if v is not None),
        },
    )
    conn.commit()
    return {"dataset": dataset, "total": total, "rows": rows, "truncated": total > len(rows)}


def _shown_property_names(conn: Connection, rows: list[dict[str, Any]]) -> None:
    """Replace each row's ``properties`` with the names as shown (Knowledge merges and
    renames followed, migration 0034), keeping the written ones in
    ``written_properties`` for the property filter. One query for all rows."""
    for r in rows:
        r["written_properties"] = list(r["properties"] or [])
    if not name_merges():  # before migration 0034: as written
        return
    mapped = shown_name_map(conn, (("property", n) for r in rows for n in r["written_properties"]))
    if not mapped:
        return
    for r in rows:
        r["properties"] = apply_shown_names(r["written_properties"], "property", mapped)


def _shown_names(conn: Connection, rows: list[dict[str, Any]]) -> None:
    """Properties and companies of conversation records as shown in Knowledge."""
    _shown_property_names(conn, rows)
    mapped = shown_name_map(conn, (("organization", n) for r in rows for n in r["entities"]))
    if mapped:
        for r in rows:
            r["entities"] = apply_shown_names(r["entities"], "organization", mapped)


def _group_sql(group_by: str) -> tuple[str, str]:
    """(FROM addition, key expression) for a grouping over alias ``m``."""
    local = "(m.occurred_at AT TIME ZONE %(tz)s)"
    return {
        "mailbox": ("", "m.mailbox_address"),
        "sender": ("", "coalesce(m.sender, '(unknown)')"),
        "sender_domain": ("", "coalesce(nullif(split_part(m.sender, '@', 2), ''), '(unknown)')"),
        "label": (", unnest(m.yes_labels) AS lbl", "lbl"),
        "property": (f", unnest({shown_names('m.properties', 'property')}) AS prop", "prop"),
        "entity": (f", unnest({shown_names('m.entities', 'organization')}) AS ent", "ent"),
        "day": ("", f"date_trunc('day', {local})::date::text"),
        "week": ("", f"date_trunc('week', {local})::date::text"),
        "month": ("", f"date_trunc('month', {local})::date::text"),
    }[group_by]


def report_groups(
    conn: Connection,
    principal: Principal,
    dataset: str,
    group_by: str,
    filters: Filters = NO_FILTERS,
    *,
    person: str | None = None,
    tz: str = "America/Chicago",
    action: str = "report_groups",
) -> dict[str, Any]:
    """Message counts per group, with action-item and risk counts inside each group.

    Grouping by mailbox counts every authorized copy (each mailbox holds its
    own); every other grouping counts a message once.
    """
    if group_by not in GROUPS:
        raise ValueError(f"group_by must be one of {', '.join(GROUPS)}")
    where, extra = _dataset_where(conn, dataset, person)
    auth = authorize(conn, principal)
    join, key = _group_sql(group_by)  # after authorize: it notes migration 0034
    groups: list[dict[str, Any]] = []
    if not auth.empty:
        slim = (
            _tally(conn, group_by, filters) if dataset == "messages" and not filters.label else None
        )
        messages, source = slim or _report_messages(
            conn, dataset, where, "person_key" in extra, filters, group_by == "mailbox"
        )
        found = conn.execute(
            f"""
            SELECT {key} AS key, count(*) AS messages,
                   count(*) FILTER (WHERE m.yes_labels && %(action_labels)s::text[]) AS actions,
                   count(*) FILTER (WHERE m.yes_labels && %(risk_labels)s::text[]) AS risks,
                   count(*) FILTER (WHERE m.disposition = 'review') AS flagged,
                   min(m.occurred_at) AS first_at, max(m.occurred_at) AS last_at
            FROM ({messages}) m {join}
            GROUP BY 1
            ORDER BY {"1 DESC" if group_by in ("day", "week", "month") else "2 DESC, 1"}
            LIMIT 1000
            """,  # noqa: S608 - fragments are constants; values are bound parameters
            _params(auth, filters) | extra | source | {"tz": tz},
        ).fetchall()
        groups = [
            {
                "key": g["key"],
                "messages": int(g["messages"]),
                "actions": int(g["actions"]),
                "risks": int(g["risks"]),
                "flagged": int(g["flagged"]),
                "first_at": g["first_at"].isoformat(),
                "last_at": g["last_at"].isoformat(),
            }
            for g in found
        ]
    _audit(
        conn, principal, action, {"dataset": dataset, "group_by": group_by, "groups": len(groups)}
    )
    conn.commit()
    return {"dataset": dataset, "group_by": group_by, "groups": groups}


def _level(value: str | None, name: str) -> str | None:
    if value is None or not value.strip():
        return None
    value = value.strip().lower()
    if value not in (*RATING_LEVELS, UNRATED):
        raise ValueError(f"{name} must be low, medium, high or unrated")
    return value


def _has_label_lookup(conn: Connection) -> bool:
    """True once migration 0021 (the index-backed published_labelled) is applied."""
    row = conn.execute(
        "SELECT to_regprocedure('ci.published_labelled(text[], timestamptz, timestamptz)')"
        " IS NOT NULL AS ok"
    ).fetchone()
    return bool(row and row["ok"])


# Risk emails in a time range, one row per message (copies collapsed after the
# grants apply), with every column _row shows. From the label index
# (migration 0021); _RISK_ROWS_SLOW is the same through the views, for a
# database without it.
_RISK_ROWS = f"""
    SELECT DISTINCT ON (coalesce(h.internet_message_id, h.communication_id::text),
                        coalesce(h.content_fingerprint, ''))
           h.communication_id::text AS communication_id, h.occurred_at, h.title, h.source_url,
           h.mailbox_address, h.direction, h.sender, h.yes_labels, h.uncertain_labels,
           h.disposition, h.summary, h.action_text, h.action_for, h.due_text, h.risk_text,
           h.properties, h.entities, h.attachments, h.risk_impact, h.risk_likelihood,
           h.risk_reason
    FROM published_labelled(%(risk_labels)s::text[], %(since)s, %(until)s) h
    WHERE {_EMAIL_AUTH.format(a="h")}
      AND h.occurred_at >= %(since)s AND h.occurred_at < %(until)s
      AND (%(mailbox)s::text IS NULL OR h.mailbox_address = %(mailbox)s)
    ORDER BY coalesce(h.internet_message_id, h.communication_id::text),
             coalesce(h.content_fingerprint, ''), h.occurred_at DESC, h.communication_id
"""  # noqa: S608 - fragments are constants; values are bound parameters

_RANK = {"low": 1, "medium": 2, "high": 3}


def _domain(sender: str | None) -> str:
    part = sender.split("@")[1] if sender and "@" in sender else ""
    return part or "(unknown)"


def _top(counts: dict[str, int], n: int) -> list[tuple[str, int]]:
    """Largest first, ties by name (the reports' ORDER BY count DESC, key)."""
    return sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[:n]


def risk_overview(
    conn: Connection,
    principal: Principal,
    *,
    days: int = 30,
    mailbox: str | None = None,
    category: str | None = None,
    property: str | None = None,
    impact: str | None = None,
    likelihood: str | None = None,
    tz: str = "America/Chicago",
    now: datetime | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
    source: str = "email",
) -> dict[str, Any]:
    """Project-risk emails in a window (the last ``days``, or ``since`` to ``until``,
    at most 366 days), with counts by period, category, property,
    company and mailbox, and the impact x likelihood matrix.

    Built from stored labels, the AI's one-line risk text, the property names it
    extracted (as written in the email, or the registry's canonical name) and the
    AI's impact and likelihood rating of each risk email (migration 0017). The
    ratings are uncalibrated AI proposals; emails not rated yet count as unrated.
    ``impact``/``likelihood`` (low, medium, high or unrated) narrow everything
    except the matrix, which always shows every cell of the other filters.

    ``source``: email (the default, the console's Risk page), all, or one of teams,
    dialpad and fireflies (``ci_retrieval.sources``). Those records have no rating,
    so they count as unrated, and no mailbox.

    One query reads the risk emails of this window and the one before (from the
    label index, migration 0021); every count and the newest 200 for the feed are
    made from those rows.
    """
    source = sources.check(source)
    impact, likelihood = _level(impact, "impact"), _level(likelihood, "likelihood")
    end = (until or now or datetime.now(UTC)).astimezone(UTC)
    since = since.astimezone(UTC) if since is not None else None
    if since is not None:  # an exact period; the previous one is as long, just before it
        start = max(since, end - timedelta(days=366))
        if start >= end:
            raise ValueError("since must be before until")
        days = max(1, math.ceil((end - start).total_seconds() / 86400))
        prev_start = start - (end - start)
    else:
        days = max(1, min(days, 366))
        start, prev_start = end - timedelta(days=days), end - timedelta(days=2 * days)
    zone = ZoneInfo(tz)
    unit = "day" if days <= 14 else "week"
    out: dict[str, Any] = {
        "days": days,
        "since": start.isoformat(),
        "until": end.isoformat(),
        "total": 0,
        "previous_total": 0,
        "series": [],
        "by_category": [],
        "by_company": [],
        "by_mailbox": [],
        "by_property": [],
        "co_signals": {},
        "matrix": {"rated": 0, "unrated": 0, "cells": []},
        "category_series": {"periods": [], "categories": []},
        "heatmap": {"periods": [], "rows": []},
        "top_properties": [],
        "items": [],
    }
    if source != "email":
        out |= {"source": source, "by_source": {}, "sources_note": sources.CLASSIFIED_NOTE}
    auth = authorize(conn, principal)
    if not auth.empty:
        ratings = _has_ratings(conn)
        p = _params(auth, Filters(mailbox=mailbox, since=prev_start, until=end)) | {
            "risk_labels": list(RISK_LABELS)
        }
        fast = ratings and _has_label_lookup(conn)
        sql = _RISK_ROWS if fast else f"SELECT * FROM ({_messages(_RISK_WHERE, ratings=ratings)}) m"  # noqa: S608
        found = (
            [dict(r) for r in conn.execute(sql, p).fetchall()] if sources.has_email(source) else []
        )
        if sources.has_conversations(source) and not mailbox:
            found += sources.records(
                conn,
                principal,
                source,
                since=prev_start,
                until=end,
                labels=RISK_LABELS,
                risks=principal.risk_only,
            )
        _shown_property_names(conn, found)
        prop = property.strip().casefold() if property and property.strip() else None

        def keep(r: dict[str, Any]) -> bool:  # category and property, as _FILTERS had them
            if category and category not in r["yes_labels"]:
                return False
            return prop is None or any(
                prop in (n or "").casefold() for n in (*r["written_properties"], *r["properties"])
            )

        def rated(r: dict[str, Any]) -> bool:
            return (impact is None or (r["risk_impact"] or UNRATED) == impact) and (
                likelihood is None or (r["risk_likelihood"] or UNRATED) == likelihood
            )

        every = [r for r in found if keep(r) and r["occurred_at"] >= start]
        current = [r for r in every if rated(r)]
        previous = [r for r in found if keep(r) and rated(r) and r["occurred_at"] < start]
        out["total"], out["previous_total"] = len(current), len(previous)

        def bucket(at: datetime) -> date:
            local = at.astimezone(zone).date()
            return local - timedelta(days=local.weekday()) if unit == "week" else local

        first, last = bucket(start), bucket(end)
        step = timedelta(days=7 if unit == "week" else 1)
        period_days = [first + step * i for i in range((last - first) // step + 1)]
        periods = [d.isoformat() for d in period_days]
        per_total: dict[str, int] = {}
        per_cat: dict[str, dict[str, int]] = {}
        companies: dict[str, int] = {}
        mailboxes: dict[str, int] = {}
        signals: dict[str, int] = {}
        props: dict[str, int] = {}
        for r in current:
            period = bucket(r["occurred_at"]).isoformat()
            per_total[period] = per_total.get(period, 0) + 1
            for label in r["yes_labels"]:
                if label.startswith(CATEGORY_PREFIX):
                    counts = per_cat.setdefault(label, {})
                    counts[period] = counts.get(period, 0) + 1
                if label in CO_SIGNALS:
                    signals[label] = signals.get(label, 0) + 1
            domain = _domain(r["sender"])
            companies[domain] = companies.get(domain, 0) + 1
            if r["mailbox_address"]:
                mailboxes[r["mailbox_address"]] = mailboxes.get(r["mailbox_address"], 0) + 1
            if source != "email":
                origin = r.get("provider") or "email"
                out["by_source"][origin] = out["by_source"].get(origin, 0) + 1
            for name in r["properties"]:
                props[name] = props.get(name, 0) + 1
        out["series"] = [{"period": d, "risks": per_total.get(d, 0)} for d in periods]
        out["category_series"] = {
            "periods": periods,
            "categories": sorted(
                (
                    {"label": label, "counts": [counts.get(d, 0) for d in periods]}
                    for label, counts in per_cat.items()
                ),
                key=lambda c: (-sum(c["counts"]), c["label"]),
            ),
        }
        out["by_category"] = [
            {"label": c["label"], "risks": sum(c["counts"])}
            for c in out["category_series"]["categories"]
        ]
        out["by_company"] = [{"domain": k, "risks": n} for k, n in _top(companies, 10)]
        out["by_mailbox"] = [{"mailbox": k, "risks": n} for k, n in _top(mailboxes, 10)]
        out["co_signals"] = signals
        top = _top(props, 15)
        out["by_property"] = [{"property": k, "risks": n} for k, n in top]
        names = {k for k, _ in top[:10]}
        detail: dict[str, dict[str, Any]] = {
            k: {"high": 0, "worst": None, "last": None} for k in names
        }
        heat: dict[str, dict[str, int]] = {k: {} for k in names}
        for r in current:
            score = (
                _RANK[r["risk_impact"]] * _RANK[r["risk_likelihood"]]
                if r["risk_impact"] and r["risk_likelihood"]
                else None
            )
            period = bucket(r["occurred_at"]).isoformat()
            for name in r["properties"]:
                if name not in names:
                    continue
                d = detail[name]
                d["high"] += r["risk_impact"] == "high"
                if score is not None and (d["worst"] is None or score > d["worst"]):
                    d["worst"] = score
                if d["last"] is None or r["occurred_at"] > d["last"]:
                    d["last"] = r["occurred_at"]
                heat[name][period] = heat[name].get(period, 0) + 1
        before: dict[str, int] = {}
        for r in previous:
            for name in r["properties"]:
                if name in names:
                    before[name] = before.get(name, 0) + 1
        out["top_properties"] = [
            {
                "property": k,
                "risks": n,
                "previous": before.get(k, 0),
                "high_impact": detail[k]["high"],
                "worst_score": detail[k]["worst"],
                "last_at": detail[k]["last"].isoformat(),
            }
            for k, n in top[:10]
        ]
        out["heatmap"] = {
            "periods": periods,
            "rows": [
                {"property": k, "counts": [heat[k].get(d, 0) for d in periods]} for k, _ in top[:10]
            ],
        }
        # The matrix ignores the impact/likelihood filter so every cell stays visible.
        cells: dict[tuple[str, str], int] = {}
        for r in every:
            key = (r["risk_impact"] or UNRATED, r["risk_likelihood"] or UNRATED)
            cells[key] = cells.get(key, 0) + 1
        unrated = sum(n for (i, _), n in cells.items() if i == UNRATED)
        out["matrix"] = {
            "rated": len(every) - unrated,
            "unrated": unrated,
            "cells": [
                {"impact": i, "likelihood": li, "risks": cells.get((i, li), 0)}
                for i in reversed(RATING_LEVELS)
                for li in RATING_LEVELS
            ],
        }
        newest = sorted(
            current, key=lambda r: (r["occurred_at"], r["communication_id"]), reverse=True
        )[:200]
        out["items"] = [_row(r) for r in newest]
        outlook_links(conn, principal, [i for i in out["items"] if "source" not in i])
        if source != "email":
            out["items"] = [{"source": "email"} | i for i in out["items"]]
    _audit(
        conn,
        principal,
        "risk_overview",
        {
            "result_ids": [i["communication_id"] for i in out["items"]],
            "total": out["total"],
            "providers": sorted({i.get("source", "email") for i in out["items"]}),
        },
    )
    conn.commit()
    return out


def source_groups(
    conn: Connection,
    principal: Principal,
    dataset: str,
    group_by: str,
    filters: Filters = NO_FILTERS,
    *,
    source: str = "all",
    person: str | None = None,
    tz: str = "America/Chicago",
    action: str = "report_groups",
) -> dict[str, Any]:
    """``report_groups`` over email, Teams, Dialpad and Fireflies together: the same
    groups, each with its count per source. ``group_by="source"`` counts the sources.

    Mailbox groups and the mailbox filter are about email only. A person with a
    step-2 profile has confirmed action items only in email; items in other sources
    that name them are counted apart (``possible_not_counted``)."""
    source = sources.check(source)
    if group_by not in (*GROUPS, "source"):
        raise ValueError(f"group_by must be one of source, {', '.join(GROUPS)}")
    if dataset not in DATASETS:
        raise ValueError(f"dataset must be one of {', '.join(DATASETS)}")
    groups: dict[str, dict[str, Any]] = {}

    def add(key: str, origin: str, g: dict[str, Any]) -> None:
        into = groups.setdefault(
            key,
            {"key": key, "messages": 0, "actions": 0, "risks": 0, "flagged": 0,
             "first_at": g["first_at"], "last_at": g["last_at"], "by_source": {}},
        )  # fmt: skip
        for name in ("messages", "actions", "risks", "flagged"):
            into[name] += g[name]
        into["by_source"][origin] = into["by_source"].get(origin, 0) + g["messages"]
        for name, pick in (("first_at", min), ("last_at", max)):
            into[name] = pick(into[name], g[name], key=datetime.fromisoformat)

    if sources.has_email(source):
        # Every email is in exactly one month, so the months add up to the total.
        mail = report_groups(
            conn,
            principal,
            dataset,
            "month" if group_by == "source" else group_by,
            filters,
            person=person,
            tz=tz,
            action=action,
        )
        for g in mail["groups"]:
            add("email" if group_by == "source" else g["key"], "email", g)
    out: dict[str, Any] = {"dataset": dataset, "group_by": group_by, "source": source}
    if sources.has_conversations(source) and group_by != "mailbox" and not filters.mailbox:
        addresses = sorted({a.strip().lower() for a in (person or "").split(",") if a.strip()})
        profile = person_profile(conn, person) if dataset == "actions" else None
        if profile is not None:
            addresses = sorted({*profile["addresses"]})
        rows = sources.records(
            conn,
            principal,
            source,
            since=filters.since,
            until=filters.until,
            labels=RISK_LABELS if dataset == "risks" else None,
            label=filters.label,
            sender=filters.sender,
            property=filters.property,
            entity=filters.entity,
            actions=dataset == "actions",
            people=addresses or None if dataset == "actions" else None,
        )
        if profile is not None:
            out["possible_not_counted"] = len({r["unit"] for r in rows})
            rows = []
        _shown_names(conn, rows)
        zone = ZoneInfo(tz)
        seen: set[tuple[str, str]] = set()
        for r in rows:
            at = r["occurred_at"].astimezone(zone).date()
            domain = _domain(r["sender"])
            keys = {
                "source": [r["provider"]],
                "sender": [r["sender"] or r["sender_name"] or "(unknown)"],
                "sender_domain": [domain],
                "label": r["yes_labels"],
                "property": r["properties"],
                "entity": r["entities"],
                "day": [at.isoformat()],
                "week": [(at - timedelta(days=at.weekday())).isoformat()],
                "month": [at.replace(day=1).isoformat()],
            }[group_by]
            when = r["occurred_at"].isoformat()
            for key in dict.fromkeys(keys):
                if (key, r["unit"]) in seen:  # one meeting recorded by several accounts
                    continue
                seen.add((key, r["unit"]))
                add(
                    key,
                    r["provider"],
                    {
                        "messages": 1,
                        "actions": int(bool({*r["yes_labels"]} & {*ACTION_LABELS})),
                        "risks": int(bool({*r["yes_labels"]} & {*RISK_LABELS})),
                        "flagged": int(r["disposition"] == "review"),
                        "first_at": when,
                        "last_at": when,
                    },
                )
        out["sources_note"] = sources.CLASSIFIED_NOTE
        _audit(
            conn,
            principal,
            action,
            {
                "dataset": dataset,
                "group_by": group_by,
                "count": len(rows),
                "providers": sorted({r["provider"] for r in rows}),
            },
        )
        conn.commit()
    listed = list(groups.values())
    if group_by in ("day", "week", "month"):
        listed.sort(key=lambda g: g["key"], reverse=True)
    else:
        listed.sort(key=lambda g: (-g["messages"], g["key"]))
    return out | {"groups": listed}


def review_queue(
    conn: Connection,
    principal: Principal,
    *,
    mode: str,
    label: str | None = None,
    exclude: list[str] | None = None,
    since_days: int = 0,
    limit: int = 20,
) -> dict[str, Any]:
    """Messages to hand-review, skipping ``exclude`` (already reviewed by this person).

    ``random`` is an unbiased sample: only reviews of random picks give honest
    precision and recall. ``uncertain`` picks messages with a label in the
    review band; ``label`` picks messages the AI marked yes or uncertain for
    one label. Both help tune thresholds but over-represent hard cases.
    """
    if mode not in REVIEW_MODES:
        raise ValueError(f"mode must be one of {', '.join(REVIEW_MODES)}")
    if mode == "label" and not label:
        raise ValueError("pick a label to review")
    since = datetime.now(UTC) - timedelta(days=since_days) if since_days else None
    where = {
        "random": "",
        "uncertain": "AND cardinality(cl.uncertain_labels) > 0",
        "label": "AND (%(rlabel)s = ANY(cl.yes_labels) OR %(rlabel)s = ANY(cl.uncertain_labels))",
    }[mode]
    auth = authorize(conn, principal)
    rows: list[dict[str, Any]] = []
    if not auth.empty:
        found = conn.execute(
            f"SELECT m.* FROM ({_messages(where)}) m"  # noqa: S608
            " WHERE NOT (m.communication_id = ANY(%(exclude)s::text[]))"
            f" ORDER BY {'random()' if mode != 'uncertain' else 'm.occurred_at DESC'}"
            " LIMIT %(limit)s",
            _params(auth, Filters(since=since))
            | {"rlabel": label, "exclude": exclude or [], "limit": max(1, min(limit, 50))},
        ).fetchall()
        rows = [_row(r) for r in found]
        outlook_links(conn, principal, rows)
    _audit(
        conn,
        principal,
        "review_queue",
        {"mode": mode, "result_ids": [r["communication_id"] for r in rows]},
    )
    conn.commit()
    return {"mode": mode, "label": label, "items": rows}


def message_labels(
    conn: Connection, principal: Principal, communication_id: str
) -> dict[str, Any] | None:
    """The classifier's per-label output for one message, if the caller may read it."""
    auth = authorize(conn, principal)
    rows = []
    if not auth.empty:
        rows = conn.execute(
            "SELECT l.run_id, l.model, l.policy_version, l.label, l.probability, l.decision"  # noqa: S608
            f" FROM published_classification_labels l"
            f" WHERE l.communication_id = %(id)s::uuid AND {_AUTH.format(a='l')}",
            _params(auth, Filters()) | {"id": communication_id},
        ).fetchall()
    _audit(
        conn,
        principal,
        "message_labels",
        {"found": bool(rows), "result_ids": [communication_id] if rows else []},
    )
    conn.commit()
    if not rows:
        return None
    first = rows[0]
    return {
        "communication_id": communication_id,
        "run_id": first["run_id"],
        "model": first["model"],
        "policy_version": first["policy_version"],
        "labels": {
            r["label"]: {"probability": r["probability"], "decision": r["decision"]} for r in rows
        },
    }
