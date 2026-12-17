"""``ci`` commands for the real-mail run: tenant, grants, capture, process, stats,
search, actionable and the MCP server. Each opens its own connections with the
least-privileged application role it needs.
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from collections import Counter
from typing import Any

from ci_cli import backends
from ci_cli.seed import CORPUS_KEY, READER_ALL_ROLE
from ci_core import ops
from ci_core.db import AppRole, Connection, connect, required
from ci_core.operator import OperatorError, approve_all_enrolled, audit, set_mode
from ci_core.settings import GraphBackend, Settings, load_settings
from ci_email.capture import NORMALIZER_VERSION, capture_window
from ci_email.fixture import FixtureGraphClient
from ci_email.inventory import sync_inventory
from ci_email.process import (
    process_all,
    record_usage,
    requeue_failed_attachments,
    requeue_for_remask,
    requeue_skipped,
    requeue_unextracted_attachments,
    requeue_unscreened,
    requeue_zips_and_large_attachments,
    retry_failed,
)
from ci_email.resolutions import resolve_pending_actions
from ci_email.risk_ratings import rate_pending_risks
from ci_processing.chunking import CHUNKER_VERSION
from ci_processing.classification import POLICY_VERSION
from ci_retrieval import knowledge as kb
from ci_retrieval import search as retrieval
from ci_retrieval.identity import Principal, resolve_principal

log = logging.getLogger("ci")


def _tenant_id(settings: Settings) -> str:
    if settings.graph_backend is GraphBackend.FIXTURE:
        return FixtureGraphClient.from_directory().tenant.tenant_id
    settings.require("graph_tenant_id")
    return settings.graph_tenant_id or ""


def connection_and_corpus(conn: Connection, settings: Settings) -> tuple[str, str]:
    row = conn.execute(
        "SELECT c.id::text AS connection_id, k.id::text AS corpus_id"
        " FROM source_connections c, corpora k"
        " WHERE c.provider = 'email' AND c.account_ref = %s AND k.corpus_key = %s",
        (_tenant_id(settings), CORPUS_KEY),
    ).fetchone()
    if row is None:
        raise OperatorError("tenant not registered; run `ci tenant init` (or `ci seed` locally)")
    return row["connection_id"], row["corpus_id"]


def tenant_init(conn: Connection, actor: str) -> None:
    settings = load_settings()
    tenant = _tenant_id(settings)
    connection = required(
        conn.execute(
            "INSERT INTO source_connections (provider, account_ref, display_name, enabled)"
            " VALUES ('email', %s, 'Finishes Solutions Microsoft 365', true)"
            " ON CONFLICT (provider, account_ref) DO UPDATE SET enabled = true RETURNING id::text",
            (tenant,),
        ).fetchone()
    )["id"]
    corpus = required(
        conn.execute(
            "INSERT INTO corpora (corpus_key, description)"
            " VALUES (%s, 'Mail from enrolled mailboxes')"
            " ON CONFLICT (corpus_key) DO UPDATE SET corpus_key = EXCLUDED.corpus_key"
            " RETURNING id::text",
            (CORPUS_KEY,),
        ).fetchone()
    )["id"]
    if not conn.execute(
        "SELECT 1 FROM access_grants WHERE corpus_id = %s AND principal_type = 'entra_app_role'"
        " AND principal_id = %s AND revoked_at IS NULL",
        (corpus, READER_ALL_ROLE),
    ).fetchone():
        conn.execute(
            "INSERT INTO access_grants (corpus_id, principal_type, principal_id, granted_by)"
            " VALUES (%s, 'entra_app_role', %s, %s)",
            (corpus, READER_ALL_ROLE, actor),
        )
    if not conn.execute("SELECT 1 FROM runtime_config WHERE is_active").fetchone():
        set_mode(conn, "test", actor, note="ci tenant init")
    audit(conn, actor, "tenant_init", "source_connection", connection)
    print(f"tenant registered (connection {connection}); mode: test")


def inventory_sync(conn: Connection, actor: str) -> None:
    settings = load_settings()
    connection, corpus = connection_and_corpus(conn, settings)
    summary = sync_inventory(conn, backends.graph_client(settings), connection, corpus, actor)
    print(f"inventory: {dict(sorted(summary.states.items()))}")


def include_all_enrolled(conn: Connection, actor: str) -> None:
    count = approve_all_enrolled(conn, "test", actor)
    print(f"approved {count} enrolled mailbox(es) for test; exclusions still win")


def grant(conn: Connection, args: argparse.Namespace, actor: str) -> None:
    corpus = required(
        conn.execute("SELECT id::text FROM corpora WHERE corpus_key = %s", (CORPUS_KEY,)).fetchone()
    )["id"]
    if args.action == "list":
        for r in conn.execute(
            "SELECT principal_type, principal_id, granted_by, valid_from FROM access_grants"
            " WHERE corpus_id = %s AND revoked_at IS NULL ORDER BY valid_from",
            (corpus,),
        ).fetchall():
            print(f"{r['principal_type']:<15} {r['principal_id']:<40} by {r['granted_by']}")
        return
    oid = args.user
    if getattr(args, "me", False):
        oid = resolve_principal(load_settings()).oid
    if not oid:
        raise OperatorError("give --me or --user OBJECT_ID")
    if args.action == "revoke":
        conn.execute(
            "UPDATE access_grants SET revoked_at = now() WHERE corpus_id = %s"
            " AND principal_type = 'entra_user' AND principal_id = %s AND revoked_at IS NULL",
            (corpus, oid),
        )
        audit(conn, actor, "grant_revoke", "corpus", corpus, {"principal": oid})
        print(f"revoked read access for {oid}")
        return
    conn.execute(
        "INSERT INTO access_grants (corpus_id, principal_type, principal_id, granted_by)"
        " SELECT %s, 'entra_user', %s, %s WHERE NOT EXISTS (SELECT 1 FROM access_grants"
        " WHERE corpus_id = %s AND principal_type = 'entra_user' AND principal_id = %s"
        " AND revoked_at IS NULL)",
        (corpus, oid, actor, corpus, oid),
    )
    audit(conn, actor, "grant_add", "corpus", corpus, {"principal": oid})
    print(f"granted read access on {CORPUS_KEY} to {oid}")


def _role_connect(role: AppRole | None) -> Connection:
    return connect(role=role)


def capture_profile(settings: Settings) -> dict[str, Any]:
    """Processing profile stamped on new versions (changing it reprocesses)."""
    return {
        "normalizer": NORMALIZER_VERSION,
        "chunker": CHUNKER_VERSION,
        "classifier_policy": POLICY_VERSION,
        "embedding_dimensions": settings.embedding_dimensions,
        # The first deployment only: a second one for capacity is the same model and
        # must not change the profile (which would capture every email again).
        "embedding_model": settings.azure_openai_embedding_deployment.split(",")[0].strip()
        if settings.embedder.value != "fake"
        else "fake-hashing-v1",
    }


def refresh_counts(*, changed: bool = False) -> None:
    """Recount the stored dashboard and coverage counts (migration 0038), on a
    connection of its own. Called on every scheduler and processing tick: the
    database counts only when a run finished since the last recount (or
    ``changed``: the CLI's work records no run) and that recount is at least 5
    minutes old. It never fails the run."""
    try:
        with connect(role="ci_ingest") as conn:
            ops.refresh_counts(conn, changed=changed)
            # The activity log keeps what was asked for a limited time (0044).
            emptied = ops.purge_audit_requests(conn, load_settings().audit_request_days)
            if emptied:
                log.info("activity log: emptied the request of %d old row(s)", emptied)
    except Exception as exc:  # e.g. the connection: the run's result stands
        log.warning("counts not refreshed: %s", type(exc).__name__)


def capture(args: argparse.Namespace) -> None:
    settings = load_settings()
    results = capture_window(
        _role_connect,
        backends.graph_client(settings),
        hours=args.hours,
        include_sent=settings.email_include_sent,
        profile=capture_profile(settings),
        workers=args.workers,
    )
    refresh_counts(changed=True)  # the CLI records no run
    total: Counter[str] = Counter()
    for r in results:
        total.update(r.counts)
        status = (
            f"error={r.error}"
            if r.error
            else ", ".join(f"{k}={v}" for k, v in sorted(r.counts.items()))
        )
        print(f"{r.address:<45} {status}")
    failed = sum(1 for r in results if r.error)
    print(f"\n{len(results)} mailboxes, {failed} failed: {dict(sorted(total.items()))}")


def process(args: argparse.Namespace) -> None:
    settings = load_settings()
    if args.retry_failed:
        with connect(role="ci_ingest") as conn:
            print(f"requeued {retry_failed(conn)} failed version(s)")
    if args.retry_attachments:
        with connect(role="ci_ingest") as conn:
            count = requeue_failed_attachments(conn)
            conn.commit()
        print(f"requeued {count} message(s) whose attachments failed to read")
    if args.retry_zips_and_large:
        with connect(role="ci_ingest") as conn:
            count = requeue_zips_and_large_attachments(conn, settings.attachment_max_bytes)
            conn.commit()
        print(f"requeued {count} message(s) with a ZIP or an attachment now under the size limit")
    if args.extract_pending:
        with connect(role="ci_ingest") as conn:
            count = requeue_unextracted_attachments(conn, args.limit or None)
            conn.commit()
        print(f"requeued {count} message(s) whose attachments were never read")
    if args.remask:
        with connect(role="ci_ingest") as conn:
            count = requeue_for_remask(conn)
            conn.commit()
        print(f"requeued {count} message(s) to be reprocessed under the masking rules")
    if args.retry_skipped:
        with connect(role="ci_ingest") as conn:
            count = requeue_skipped(conn, args.domain)
            conn.commit()
        print(f"requeued {count} skipped bulk/automated message(s) to be processed in full")
    if args.rescreen:
        with connect(role="ci_ingest") as conn:
            count = requeue_unscreened(conn)
            conn.commit()
        print(f"requeued {count} message(s) processed while a check was switched off")
    if args.limit == 0:  # requeue only; the Function App's process timer picks them up
        return
    with connect(role="ci_ingest") as conn:
        schedule = ops.read_schedule(conn)
    modelled = backends.with_model(settings, schedule)
    configured = backends.with_switches(backends.processing_backends(modelled), settings, schedule)
    try:
        counts = process_all(
            lambda: connect(role="ci_ingest"),
            configured,
            limit=args.limit,
            workers=args.workers,
        )
        # Impact and likelihood of project-risk emails, for the Risk page's matrix.
        counts.update(
            rate_pending_risks(
                lambda: connect(role="ci_ingest"),
                backends.risk_rater(modelled, configured.meter),
                workers=args.workers,
            )
        )
        counts.update(
            resolve_pending_actions(
                lambda: connect(role="ci_ingest"),
                backends.action_resolver(modelled, configured.meter),
                workers=args.workers,
            )
        )
    finally:
        if configured.meter is not None:
            with connect(role="ci_ingest") as conn:
                record_usage(conn, configured.meter.drain(), source="cli")
                conn.commit()
    refresh_counts(changed=True)  # the CLI records no run
    print(f"processed: {dict(sorted(counts.items()))}")


def resolve(args: argparse.Namespace) -> None:
    """``ci resolve``: check action items that have replies, newest activity first,
    without the run's time budget (a catch-up after a backfill)."""
    settings = load_settings()
    with connect(role="ci_ingest") as conn:
        schedule = ops.read_schedule(conn)
    modelled = backends.with_model(settings, schedule)
    configured = backends.with_switches(backends.processing_backends(modelled), settings, schedule)
    try:
        counts = resolve_pending_actions(
            lambda: connect(role="ci_ingest"),
            backends.action_resolver(modelled, configured.meter),
            limit=args.limit,
            workers=args.workers,
            max_seconds=None,
        )
    finally:
        if configured.meter is not None:
            with connect(role="ci_ingest") as conn:
                record_usage(conn, configured.meter.drain(), source="cli")
                conn.commit()
    print(f"resolutions: {dict(sorted(counts.items()))}")


def stats() -> None:
    with connect(role="ci_ingest") as conn:
        sections = {
            "versions by state": "SELECT processing_state AS k, count(*) AS n"
            " FROM communication_versions GROUP BY 1 ORDER BY 2 DESC",
            "held/rejected reasons": "SELECT hold_reason_code AS k, count(*) AS n"
            " FROM communication_versions WHERE hold_reason_code IS NOT NULL GROUP BY 1"
            " ORDER BY 2 DESC",
            "failed error codes": "SELECT last_error_code AS k, count(*) AS n"
            " FROM communication_versions WHERE processing_state = 'failed' GROUP BY 1",
            "dispositions": "SELECT disposition AS k, count(*) AS n FROM classification_runs"
            " GROUP BY 1 ORDER BY 2 DESC",
            "label = yes": "SELECT label AS k, count(*) AS n FROM classification_labels"
            " WHERE decision = 'yes' GROUP BY 1 ORDER BY 2 DESC",
            "label = review/unresolved": "SELECT label AS k, count(*) AS n"
            " FROM classification_labels WHERE decision IN ('review', 'unresolved')"
            " GROUP BY 1 ORDER BY 2 DESC",
            "attachment extraction": "SELECT extraction_status AS k, count(*) AS n"
            " FROM email_attachments GROUP BY 1 ORDER BY 2 DESC",
            "skipped by the bulk pre-filter, by sender domain (top 25)": "SELECT"
            " split_part(p.email_normalized, '@', 2) || ' ' || d.reason_code AS k, count(*) AS n"
            " FROM policy_decisions d JOIN communication_versions v ON v.id = d.version_id"
            " JOIN communication_participants cp ON cp.communication_id = v.communication_id"
            "  AND cp.role = 'from' JOIN participants p ON p.id = cp.participant_id"
            " WHERE d.check_name = 'prefilter' AND d.decision = 'reject'"
            " GROUP BY 1 ORDER BY 2 DESC LIMIT 25",
            "classification reused across copies": "SELECT (reused_from IS NOT NULL)::text AS k,"
            " count(*) AS n FROM classification_runs GROUP BY 1",
        }
        for title, query in sections.items():
            print(f"\n{title}:")
            for r in conn.execute(query).fetchall():
                print(f"  {r['k'] or '-':<45} {r['n']}")


def _principal() -> tuple[Settings, Principal]:
    settings = load_settings()
    return settings, resolve_principal(settings)


def search_check(args: argparse.Namespace) -> None:
    """Index-first vector search versus the exact scan on the real data (migration 0015)."""
    with connect(role="ci_search") as conn:
        result = retrieval.index_check(conn, args.samples)
    for key, value in result.items():
        print(f"{key}: {value}")


def search(args: argparse.Namespace) -> None:
    settings, principal = _principal()
    with connect(role="ci_search") as conn:
        result = retrieval.search(
            conn,
            principal,
            args.query,
            backends.embedder(settings, interactive=True),
            retrieval.Filters(mailbox=args.mailbox),
            args.limit,
        )
    if not result["authorized"]:
        print("You have no read grant. Run: ci grant add --me")
    for r in result["results"]:
        print(f"\n{r['received_at'][:16]}  {r['sender']}  ->  {r['mailbox']}")
        print(
            f"  {r['subject']}  [{', '.join(r['labels'])}]{'  REVIEW' if r['review_flag'] else ''}"
        )
        for e in r["excerpts"][:1]:
            print(f"  > {' '.join((e['text'] or '').split())[:240]}")
        if r["web_link"]:
            print(f"  {r['web_link']}")
    print(f"\ncoverage: {result['coverage']}")


def actionable(args: argparse.Namespace) -> None:
    settings, principal = _principal()
    del settings
    with connect(role="ci_search") as conn:
        report = retrieval.list_actionable(
            conn, principal, person=args.person, hours=args.hours, limit=args.limit
        )
    text = render_actionable(report)
    if args.out:
        with open(args.out, "w", encoding="utf-8") as f:
            f.write(text)
        print(f"wrote {args.out}")
    else:
        print(text)


def render_actionable(report: dict[str, Any]) -> str:
    who = report["person"] or "anyone (all authorized mail)"
    lines = [
        f"# Actionable email for {who}",
        "",
        f"Since {report['since'][:16]} UTC. AI-generated summaries and actions are "
        "proposals: open the email before acting on it.",
        "",
    ]

    def item(i: dict[str, Any]) -> list[str]:
        out = [
            f"- **{i['subject'] or '(no subject)'}**: from {i['sender']}, "
            f"{i['received_at'][:16]}, mailbox {i['mailbox']}"
        ]
        if i["action_ai"]:
            due = f" (due: {i['due_ai']})" if i["due_ai"] else ""
            out.append(f"  - Ask: {i['action_ai']}{due}")
        if i.get("risk_ai"):
            out.append(f"  - Risk: {i['risk_ai']}")
        if i["summary_ai"]:
            out.append(f"  - Summary: {i['summary_ai']}")
        flags = ", ".join(i["labels"]) + ("; flagged for review" if i["review_flag"] else "")
        out.append(f"  - Labels: {flags or '-'}")
        if i["web_link"]:
            out.append(f"  - [Open in Outlook]({i['web_link']})")
        return out

    lines.append(f"## Needs action ({len(report['actions'])})")
    for i in report["actions"]:
        lines.extend(item(i))
    lines += ["", f"## Project risks ({len(report['risks'])})"]
    for i in report["risks"]:
        lines.extend(item(i))
    lines += ["", f"Coverage (messages by state): {json.dumps(report['coverage'])}", ""]
    return "\n".join(lines)


def mcp() -> None:
    logging.basicConfig(stream=sys.stderr, level=logging.WARNING)
    settings, principal = _principal()
    from ci_retrieval.mcp_server import run_stdio

    run_stdio(principal, backends.embedder(settings, interactive=True), settings.admin_public_url)


def knowledge(args: argparse.Namespace) -> None:
    """``ci knowledge list|show``: what the signed-in person's mail taught the base."""
    _, principal = _principal()
    with connect(role="ci_search") as conn:
        if args.action == "list":
            result = kb.find_knowledge(
                conn, principal, args.query, kind=args.kind, limit=args.limit
            )
            if not result["authorized"]:
                print("You have no read grant. Run: ci grant add --me")
            for e in result["results"]:
                extra = e.get("email") or e.get("meaning") or ""
                print(
                    f"{e['entity_id']:>6}  {e['kind']:<12} {e['name']:<40} "
                    f"{e['messages']:>4} msgs  last {e['last_seen'][:10]}  {extra}"
                )
            return
        profile = kb.get_profile(conn, principal, args.entity_id)
    if profile is None:
        print("Not found in mail you are authorized to read.")
        return
    e = profile["entity"]
    print(f"{e['name']} ({e['kind']}, id {e['entity_id']}): {e['messages']} messages,")
    print(f"  first {e['first_seen'][:10]}, last {e['last_seen'][:10]}")
    if e["also_written"]:
        print(f"  also written: {', '.join(e['also_written'])}")
    for f in profile["facts"]:
        arrow = "->" if f["direction"] == "out" else "<-"
        role = f" ({f['role']})" if f["role"] else ""
        now = {True: " [current]", False: " [earlier]"}.get(f.get("current"), "")
        print(
            f"  {arrow} {f['relation']}{role} {f['other']['name']}{now}: "
            f"{f['messages']} msgs, {f['senders']} senders, last {f['last_seen'][:10]}"
        )
    if profile["related"]:
        print("  often with: " + ", ".join(r["name"] for r in profile["related"][:8]))
    for m in profile["recent_emails"][:5]:
        print(f"  {m['received_at'][:10]}  {m['sender']}  {m['subject']}")
