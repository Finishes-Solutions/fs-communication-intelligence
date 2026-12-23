"""Company enrollment, frozen windows, incremental reconciliation and import."""

from __future__ import annotations

import argparse
import json
import time
from collections import Counter
from collections.abc import Iterable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx

from ci_cli import backends
from ci_conversations import files, providers
from ci_conversations.pipeline import Item, MeetingBackends, history_start, ingest, source
from ci_core.azure_auth import CachedCredential, default_credential
from ci_core.db import Connection, connect, required
from ci_core.operator import audit
from ci_core.runtime import active_config
from ci_core.settings import Settings, load_settings
from ci_email.process import Backends, record_usage
from ci_processing.usage import Meter

PROVIDERS = ("teams", "dialpad", "fireflies")
ARCHIVE = "backfill-private"  # older meetings only one account may read (migration 0061)


def meeting_backends(s: Settings) -> MeetingBackends:
    meter = Meter()
    return MeetingBackends(
        backends.screener(s, meter), backends.redactor(s, meter), backends.embedder(s, meter), meter
    )


def live_meeting_backends(s: Settings) -> Backends:
    """Use the email classifier and usage meter, without the mailbox clients."""
    meter = Meter()
    return Backends(
        backends.screener(s, meter),
        backends.classifier(s, meter),
        backends.embedder(s, meter),
        redactor=backends.redactor(s, meter),
        meter=meter,
    )


def activate(
    conn: Connection, provider: str, account: str, actor: str, now: datetime, enabled: bool = True
) -> None:
    conn.execute("SELECT pg_advisory_xact_lock(745003)")
    cfg = active_config(conn)
    if not cfg.dataset or provider not in PROVIDERS or not account:
        raise ValueError("Select a valid source and active dataset")
    if not enabled:
        changed = conn.execute(
            """UPDATE conversation_sources a SET enabled=false
          FROM source_connections c WHERE a.connection_id=c.id AND c.provider=%s
          AND c.account_ref=%s AND a.dataset=ci.active_dataset() RETURNING c.id""",
            (provider, account),
        ).fetchone()
        if changed:
            audit(conn, actor, "company_paused", "source_connection", str(changed["id"]))
        return
    cid = required(
        conn.execute(
            """INSERT INTO source_connections(provider,account_ref,display_name,enabled)
        VALUES (%s,%s,%s,%s)
        ON CONFLICT(provider,account_ref) DO UPDATE SET enabled=excluded.enabled
        RETURNING id""",
            (provider, account, provider, enabled),
        ).fetchone()
    )["id"]
    corpus = required(
        conn.execute(
            """INSERT INTO corpora(corpus_key,description) VALUES(%s,%s)
        ON CONFLICT(corpus_key) DO UPDATE SET corpus_key=excluded.corpus_key RETURNING id""",
            ("company-" + provider, provider),
        ).fetchone()
    )["id"]
    row = conn.execute(
        """INSERT INTO conversation_sources
        (connection_id,dataset,activated_at,approved_by,enabled,corpus_id) VALUES(%s,%s,%s,%s,%s,%s)
        ON CONFLICT(connection_id) DO UPDATE SET enabled=excluded.enabled
        WHERE conversation_sources.dataset=excluded.dataset RETURNING activated_at""",
        (cid, cfg.dataset, now, actor, enabled, corpus),
    ).fetchone()
    if not row:
        raise ValueError("Use an isolated connection for each dataset")
    if enabled and provider not in cfg.enabled_providers:
        conn.execute("UPDATE runtime_config SET is_active=false WHERE is_active")
        conn.execute(
            """INSERT INTO runtime_config
            (mode,enabled_providers,is_active,activated_at,activated_by)
            VALUES(%s,%s,true,now(),%s)""",
            (cfg.mode, [*cfg.enabled_providers, provider], actor),
        )
    audit(
        conn,
        actor,
        "company_capture",
        "source_connection",
        str(cid),
        {"enabled": enabled, "provider": provider, "dataset": cfg.dataset},
    )


def request_backfill(
    conn: Connection, provider: str, account: str, actor: str, days: int, now: datetime
) -> datetime:
    """Extend search-only history once. The ingestion timers then import the added period."""
    if not 31 <= days <= 365:
        raise ValueError("Choose 31 to 365 days")
    src = source(conn, provider, account)
    if src["backfill_requested_at"]:
        raise ValueError("A backfill was already requested for this source")
    since = now - timedelta(days=days)
    if since >= src["activated_at"] - timedelta(days=30):
        raise ValueError("The first import already covers this period")
    conn.execute(
        """UPDATE conversation_sources SET history_since=%s,backfill_requested_at=%s
        WHERE connection_id=%s""",
        (since, now, src["connection_id"]),
    )
    audit(
        conn,
        actor,
        "company_backfill",
        "source_connection",
        str(src["connection_id"]),
        {"provider": provider, "dataset": src["dataset"], "days": days},
    )
    return since


def request_archive(
    conn: Connection, account: str, actor: str, days: int, reader: str, now: datetime
) -> datetime:
    """Import Fireflies meetings from before the current history, readable by one account.

    The start of the current history becomes the boundary: everything older is private to
    ``reader`` (Entra object id). Set in one statement with the longer history, so no older
    meeting can be stored before the limit applies. Once only."""
    if not 31 <= days <= 1095:
        raise ValueError("Choose 31 to 1095 days")
    src = source(conn, "fireflies", account)
    if src["private_before"]:
        raise ValueError("A private archive was already requested")
    if backfill_pending(conn, "fireflies", account):
        raise ValueError("Wait for the current backfill to finish")
    if not conn.execute(
        "SELECT 1 FROM reader_policies WHERE policy_key=%s", ("person:" + reader,)
    ).fetchone():
        raise ValueError("The reader has no source rules")
    boundary, since = history_start(src), now - timedelta(days=days)
    if since >= boundary:
        raise ValueError("The current history already covers this period")
    conn.execute(
        """UPDATE conversation_sources SET history_since=%s,backfill_requested_at=%s,
        private_before=%s,private_to=%s WHERE connection_id=%s""",
        (since, now, boundary, reader, src["connection_id"]),
    )
    audit(
        conn,
        actor,
        "private_archive",
        "source_connection",
        str(src["connection_id"]),
        {"provider": "fireflies", "dataset": src["dataset"], "days": days, "reader": reader},
    )
    return since


def _archive_from(conn: Connection, src: dict[str, Any]) -> datetime | None:
    """Where the private archive import continues, or None when there is nothing to read."""
    if not src.get("private_before"):
        return None
    row = conn.execute(
        "SELECT through_at FROM conversation_watermarks WHERE connection_id=%s AND stream=%s",
        (src["connection_id"], ARCHIVE),
    ).fetchone()
    start: datetime = row["through_at"] if row else src["history_since"]
    return start if start < src["private_before"] else None


def backfill_pending(conn: Connection, provider: str, account: str) -> bool:
    """True until every part of the requested earlier period has been read once."""
    try:
        src = source(conn, provider, account)
    except ValueError:
        return False
    if not src.get("backfill_requested_at"):  # also absent before migration 0056
        return False
    if src.get("private_before"):  # requested only once the ordinary backfill was complete
        return _archive_from(conn, src) is not None
    done = {
        r["stream"]
        for r in conn.execute(
            "SELECT stream FROM conversation_watermarks WHERE connection_id=%s AND through_at>=%s",
            (src["connection_id"], src["activated_at"] - timedelta(days=30)),
        ).fetchall()
    }
    needed = {"backfill", "backfill-sms"} if provider == "dialpad" else {"backfill"}
    return not needed <= done


def _only_roster_gaps(conn: Connection, cid: Any, stream: str) -> dict[str, int]:
    """The gap to record when Graph's refusal of some chats' member lists is all that
    is left of a one-time import. Those chats stay withheld; everything else was read,
    and asking again gives the same answer. Empty while anything is worth a retry."""
    left = conn.execute(
        """SELECT count(*) AS n,
          count(*) FILTER (WHERE coalesce(failure_code,'') NOT LIKE 'roster_%%') AS retry
        FROM conversation_partitions WHERE connection_id=%s AND stream=%s
          AND NOT details_ready""",
        (cid, stream),
    ).fetchone()
    return {"roster_gaps": left["n"]} if left and left["n"] and not left["retry"] else {}


def _backfill(conn: Connection, s: Settings, provider: str, account: str) -> dict[str, int]:
    """Import [history_since, activation - 30 days) for search only. Safe to restart."""
    src = source(conn, provider, account)
    if not backfill_pending(conn, provider, account):
        return {}
    cid, requested = src["connection_id"], src["backfill_requested_at"]
    since, end = src["history_since"], src["activated_at"] - timedelta(days=30)
    marks = {
        r["stream"]: r["through_at"]
        for r in conn.execute(
            "SELECT stream,through_at FROM conversation_watermarks WHERE connection_id=%s", (cid,)
        ).fetchall()
    }
    conn.commit()
    if provider == "fireflies" and src.get("private_before"):
        found_counts: Counter[str] = Counter()
        at, stop = _archive_from(conn, src), time.monotonic() + 15 * 60
        conn.commit()
        while at and at < src["private_before"] and time.monotonic() < stop:
            until = min(src["private_before"], at + timedelta(days=14))
            page = read(s, provider, at, until, conn, ARCHIVE)
            found_counts.update(
                batch(conn, meeting_backends(s), provider, account, page, ARCHIVE, until)
            )
            at = until
        return dict(found_counts)
    if provider == "fireflies":
        page = read(s, provider, since, end, conn, "backfill")
        return batch(conn, meeting_backends(s), provider, account, page, "backfill", end)
    backend = backends.processing_backends(s)
    if provider == "teams":
        # Graph filters on the last change, not the send time. Read up to the request
        # so an old message with a recent edit or reaction is not missed.
        found = (
            item
            for item in read(s, provider, since, requested, conn, "backfill")
            if item.occurred < end
        )
        try:
            return batch(conn, backend, provider, account, found, "backfill", requested)
        except RuntimeError:
            gaps = _only_roster_gaps(conn, cid, "backfill")
            if not gaps:
                raise
            return batch(conn, backend, provider, account, [], "backfill", requested, notes=gaps)
    counts: Counter[str] = Counter()
    if marks.get("backfill-sms", since) < end:
        from ci_conversations.sms import recent

        if not s.dialpad_api_key:
            raise ValueError("Missing Dialpad key")
        with httpx.Client(timeout=90) as http:
            texts = recent(
                http,
                s.dialpad_api_key.get_secret_value(),
                since,
                end,
                days=min(365, (datetime.now(UTC) - since).days + 1),
            )
        counts.update(batch(conn, backend, provider, account, texts, "backfill-sms", end))
    start = max(since, marks.get("backfill", since))
    deadline = time.monotonic() + 15 * 60
    while start < end and time.monotonic() < deadline:
        until = min(end, start + timedelta(hours=6))
        page = read(s, provider, start, until, conn, "backfill")
        counts.update(batch(conn, backend, provider, account, page, "backfill", until))
        start = until
    return dict(counts)


def account_for(s: Settings, provider: str) -> str:
    return {
        "teams": s.graph_tenant_id or "",
        "dialpad": s.dialpad_account_ref or "",
        "fireflies": s.fireflies_account_ref,
    }[provider]


def read(
    s: Settings, provider: str, since: datetime, until: datetime, conn: Connection, stream: str
) -> Iterable[Item]:
    with httpx.Client(timeout=45) as http:
        if provider == "fireflies":
            yield from providers.meetings(
                backends.fireflies_client(s), since, until, archive=stream == ARCHIVE
            )
        elif provider == "teams":
            from azure.identity import ManagedIdentityCredential

            s.require("teams_client_id", "graph_tenant_id")
            cid = source(conn, provider, account_for(s, provider))["connection_id"]
            resume = (
                {
                    r["partition_key"]: r["through_at"]
                    for r in conn.execute(
                        "SELECT partition_key,through_at FROM conversation_partitions"
                        " WHERE connection_id=%s AND stream=%s"
                        " AND through_at IS NOT NULL AND details_ready",
                        (cid, stream),
                    ).fetchall()
                }
                if stream != "reconcile"
                else {}
            )
            conn.commit()

            def mark(path: str, code: str | None) -> None:
                conn.execute(
                    """INSERT INTO conversation_partitions
                  (connection_id,stream,partition_key,through_at,failure_code,details_ready)
                  VALUES(%s,%s,%s,%s,%s,%s) ON CONFLICT(connection_id,stream,partition_key)
                  DO UPDATE SET details_ready=conversation_partitions.details_ready
                     OR excluded.details_ready,
                     through_at=greatest(conversation_partitions.through_at,
                     excluded.through_at), failure_code=excluded.failure_code, checked_at=now()""",
                    (cid, stream, path, until if code is None else None, code, code is None),
                )
                conn.commit()

            with ManagedIdentityCredential(client_id=s.teams_client_id) as identity:
                credential = CachedCredential(identity)  # asked before every page
                scope = "https://graph.microsoft.com/.default"
                yield from providers.teams(
                    http,
                    lambda: credential.get_token(scope).token,
                    since,
                    until,
                    directory_token=lambda: default_credential().get_token(scope).token,
                    resume=resume,
                    mark=mark,
                )
        elif provider == "dialpad" and s.dialpad_api_key:
            settled: set[str] = set()
            if stream == "live":
                # Poll for late text throughout the overlap. Avoid repeatedly
                # downloading a published transcript after a final recheck.
                cid = source(conn, provider, account_for(s, provider))["connection_id"]
                settled = {
                    str(r["native_id"]).removeprefix("call:")
                    for r in conn.execute(
                        """SELECT c.native_id FROM communications c
                        JOIN conversation_versions v ON v.version_id=c.active_version_id
                        WHERE c.connection_id=%s AND c.dataset_key=ci.active_dataset()
                          AND c.kind='call' AND c.occurred_at >= %s AND c.occurred_at < %s
                          AND c.last_seen_at >= v.modified_at + interval '15 minutes'""",
                        (cid, since, until),
                    ).fetchall()
                }
                conn.commit()
            yield from providers.calls(
                http, s.dialpad_api_key.get_secret_value(), since, until, settled=settled
            )
        else:
            raise ValueError("Missing provider settings")


def batch(
    conn: Connection,
    backend: Backends | MeetingBackends,
    provider: str,
    account: str,
    items: Iterable[Item],
    stream: str,
    through: datetime,
    notes: dict[str, int] | None = None,
) -> dict[str, int]:
    src = source(conn, provider, account)
    counts: Counter[str] = Counter(notes)
    for item in items:
        if stream in {"history", "sms", "backfill", "backfill-sms", ARCHIVE}:
            item = replace(item, historical=True)
        if not item.lines and not item.notes:
            counts["missing_text"] += 1
        counts[ingest(conn, backend, provider, account, item)] += 1
        if item.media and isinstance(backend, Backends) and backend.originals:
            conn.commit()
            with httpx.Client(timeout=25) as http:
                counts.update(
                    files.copy_mms(conn, backend.originals, src["connection_id"], item, http)
                )
        if backend.meter and (usage := backend.meter.drain()):
            record_usage(conn, usage, source=provider)
        conn.commit()
    conn.execute(
        """INSERT INTO conversation_watermarks VALUES(%s,%s,%s,%s)
       ON CONFLICT(connection_id,stream) DO UPDATE SET through_at=excluded.through_at,
       counts=excluded.counts WHERE conversation_watermarks.through_at<=excluded.through_at""",
        (src["connection_id"], stream, through, json.dumps(counts)),
    )
    conn.commit()
    return dict(counts)


def repair_sms(
    conn: Connection, backend: Backends, account: str, records: list[Item], through: datetime
) -> dict[str, int]:
    """A delayed export must never replace the richer participant list of a live SMS."""
    src = source(conn, "dialpad", account)
    cid = src["connection_id"]
    existing = {
        r["native_id"]
        for r in conn.execute(
            """SELECT native_id FROM communications WHERE dataset_key=ci.active_dataset()
           AND connection_id=%s AND native_id=ANY(%s)""",
            (cid, [item.native_id for item in records]),
        ).fetchall()
    }
    if backend.originals:
        with httpx.Client(timeout=30) as http:
            for item in records:
                if item.media and item.native_id in existing:
                    files.copy_mms(conn, backend.originals, cid, item, http)
                    conn.commit()
    missing = (
        replace(item, historical=item.occurred < src["activated_at"])
        for item in records
        if item.native_id not in existing
    )
    return batch(conn, backend, "dialpad", account, missing, "sms-reconcile", through)


def teams_history_pending(conn: Connection, account: str) -> bool:
    return history_pending(conn, "teams", account)


def history_pending(conn: Connection, provider: str, account: str, stream: str = "history") -> bool:
    """The timer stops after the frozen interval succeeds. Pausing never resets it.
    A chat whose member list Graph refuses never succeeds, so it does not count."""
    return (
        conn.execute(
            """SELECT 1 FROM conversation_sources a
        JOIN source_connections c ON c.id=a.connection_id
        JOIN runtime_config r ON r.is_active AND c.provider=ANY(r.enabled_providers)
        WHERE c.provider=%s AND c.account_ref=%s AND a.enabled AND c.enabled
          AND a.dataset=ci.active_dataset() AND (EXISTS (
            SELECT FROM conversation_partitions p WHERE p.connection_id=a.connection_id
            AND p.stream=%s AND NOT p.details_ready
            AND coalesce(p.failure_code,'') NOT LIKE 'roster_%%') OR NOT EXISTS (
            SELECT FROM conversation_watermarks w WHERE w.connection_id=a.connection_id
            AND w.stream=%s AND w.through_at>=a.activated_at))""",
            (provider, account, stream, stream),
        ).fetchone()
        is not None
    )


def sync(
    s: Settings, provider: str, stream: str = "live", path: Path | None = None
) -> dict[str, int]:
    if not s.processing_enabled or not s.capture_enabled:
        raise ValueError("Capture and processing switches must both be enabled")
    account = account_for(s, provider)
    with connect(role="ci_ingest") as conn:
        src = source(conn, provider, account)
        cut = src["activated_at"]
        now = datetime.now(UTC)
        if stream == "backfill":
            return _backfill(conn, s, provider, account)
        if stream == "departments":
            from ci_conversations.names import label_departments

            if provider != "dialpad" or not s.dialpad_api_key:
                raise ValueError("Dialpad is required")
            conn.commit()
            with httpx.Client(timeout=90) as http:
                return label_departments(
                    conn,
                    http,
                    s.dialpad_api_key.get_secret_value(),
                    src["connection_id"],
                    history_start(src),
                    now,
                )
        if stream == "names":
            from ci_conversations.names import refresh

            if provider != "dialpad" or not s.dialpad_api_key:
                return {}
            conn.commit()
            with httpx.Client(timeout=30) as http:
                return refresh(
                    conn,
                    http,
                    s.dialpad_api_key.get_secret_value(),
                    src["connection_id"],
                    min(now - timedelta(days=31), history_start(src)),
                    now,
                    shared=now.minute < 15,
                )
        if stream == "files":
            store = backends.original_store(s) if s.attachment_store_originals else None
            if not store:
                return {}
            with httpx.Client(timeout=40) as http:
                if provider == "teams":
                    from azure.identity import ManagedIdentityCredential

                    s.require("teams_client_id")
                    with ManagedIdentityCredential(client_id=s.teams_client_id) as identity:
                        credential = CachedCredential(identity)
                        return files.capture(
                            conn,
                            store,
                            src["connection_id"],
                            http,
                            lambda: (
                                credential.get_token(
                                    "00000003-0000-0000-c000-000000000000/.default"
                                ).token
                            ),
                        )
                return files.capture(conn, store, src["connection_id"], http)
        if stream == "mms":
            from ci_conversations.sms import recent

            if provider != "dialpad" or not s.dialpad_api_key or not s.attachment_store_originals:
                return {}
            backend = backends.processing_backends(s)
            if not backend.originals:
                return {}
            cid = src["connection_id"]
            conn.commit()
            with httpx.Client(timeout=90) as http:
                records = recent(
                    http,
                    s.dialpad_api_key.get_secret_value(),
                    cut - timedelta(days=30),
                    cut,
                    days=min(365, 31 + (now - cut).days),
                )
                # Only republish historical file-only messages previously held for no text.
                # Preserve any richer signed webhook participants and other holds.
                counts: Counter[str] = Counter()
                for item in records:
                    if not item.media:
                        continue
                    row = conn.execute(
                        """SELECT v.hold_reason_code FROM communications c
                        JOIN communication_versions v ON v.communication_id=c.id
                        WHERE c.connection_id=%s AND c.dataset_key=ci.active_dataset()
                        AND c.native_id=%s ORDER BY v.version_no DESC LIMIT 1""",
                        (cid, item.native_id),
                    ).fetchone()
                    if not row or row["hold_reason_code"] == "held:no_text":
                        counts[ingest(conn, backend, provider, account, item)] += 1
                        if backend.meter and (usage := backend.meter.drain()):
                            record_usage(conn, usage, source=provider)
                        conn.commit()
                    counts.update(files.copy_mms(conn, backend.originals, cid, item, http))
                    conn.commit()
            conn.execute(
                """INSERT INTO conversation_watermarks VALUES(%s,'mms',%s,%s)
                ON CONFLICT(connection_id,stream) DO UPDATE SET
                through_at=excluded.through_at,counts=excluded.counts""",
                (cid, cut, json.dumps(counts)),
            )
            conn.commit()
            return dict(counts)
        if stream == "sms-reconcile":
            from ci_conversations.sms import recent

            if provider != "dialpad" or not s.dialpad_api_key:
                raise ValueError("Dialpad is required")
            conn.commit()
            start = max(cut - timedelta(days=30), now - timedelta(days=2))
            with httpx.Client(timeout=90) as http:
                items = recent(http, s.dialpad_api_key.get_secret_value(), start, now)
            return repair_sms(conn, backends.processing_backends(s), account, items, now)
        if stream == "sms" and provider == "dialpad" and not path and s.dialpad_sms_report_id:
            from ci_conversations.sms import download, parse_report

            if not s.dialpad_api_key:
                raise ValueError("Missing Dialpad key")
            previous = conn.execute(
                "SELECT through_at FROM conversation_watermarks "
                "WHERE connection_id=%s AND stream='sms'",
                (src["connection_id"],),
            ).fetchone()
            start = previous["through_at"] if previous else cut - timedelta(days=30)
            if start >= cut:
                return {}
            conn.commit()
            with httpx.Client(timeout=90) as http:
                data = download(
                    http,
                    s.dialpad_api_key.get_secret_value(),
                    s.dialpad_sms_report_id.get_secret_value(),
                )
            if data is None:
                return {"waiting": 1}
            records = parse_report(data, start, cut)
            backend = backends.processing_backends(s)
            counts = Counter()
            deadline = time.monotonic() + 15 * 60
            # Checkpoint at the next *distinct* timestamp, so records with
            # identical send times cannot be skipped when restarting.
            while True:
                index = min(100, len(records))
                while (
                    index < len(records) and records[index].occurred == records[index - 1].occurred
                ):
                    index += 1
                end = records[index].occurred if index < len(records) else cut
                counts.update(batch(conn, backend, provider, account, records[:index], stream, end))
                if end >= cut or time.monotonic() >= deadline:
                    return dict(counts)
                records = records[index:]
        if stream == "sms":
            if provider != "dialpad" or not path:
                raise ValueError("Supply a Dialpad JSONL export")
            with path.open() as f:
                return batch(
                    conn,
                    backends.processing_backends(s),
                    provider,
                    account,
                    (
                        providers.dialpad_item(json.loads(line), history=True)
                        for line in f
                        if line.strip()
                    ),
                    stream,
                    cut,
                )
        row = conn.execute(
            "SELECT through_at FROM conversation_watermarks WHERE connection_id=%s AND stream=%s",
            (src["connection_id"], stream),
        ).fetchone()
        if stream == "history":
            start, end = cut - timedelta(days=30), cut
            if provider == "dialpad":
                start = max(start, row["through_at"]) if row else start
                if start >= end:
                    return {}
                conn.commit()
                # Each completed sub-window is durable. Retry a partial window
                # with native-ID deduplication, without blocking the live timer.
                backend = backends.processing_backends(s)
                counts = Counter()
                deadline = time.monotonic() + 15 * 60
                while start < end and time.monotonic() < deadline:
                    until = min(end, start + timedelta(hours=6))
                    page = read(s, provider, start, until, conn, stream)
                    counts.update(batch(conn, backend, provider, account, page, stream, until))
                    start = until
                return dict(counts)
        elif stream == "reconcile":
            start, end = max(cut - timedelta(days=30), now - timedelta(days=30)), now
        else:
            # Meetings can become visible hours after their original start.
            overlap = timedelta(hours=24 if provider == "fireflies" else 2)
            lower = cut if provider == "teams" else cut - overlap
            start = max(lower, row["through_at"] - overlap) if row else lower
            end = now
        if start >= end:
            return {}
        conn.commit()
        used: Backends | MeetingBackends = (
            (meeting_backends(s) if stream == "history" else live_meeting_backends(s))
            if provider == "fireflies"
            else backends.processing_backends(s)
        )
        try:
            found = read(s, provider, start, end, conn, stream)
            return batch(conn, used, provider, account, found, stream, end)
        except RuntimeError:
            gaps = (
                _only_roster_gaps(conn, src["connection_id"], stream)
                if provider == "teams" and stream == "history"
                else {}
            )
            if not gaps:
                raise
            return batch(conn, used, provider, account, [], stream, end, notes=gaps)


def add_parser(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    parser = sub.add_parser("conversations")
    parser.add_argument("provider", choices=(*PROVIDERS, "all"))
    parser.add_argument(
        "operation",
        choices=[
            "enable",
            "disable",
            "history",
            "backfill",
            "archive",
            "live",
            "sms",
            "sms-reconcile",
            "departments",
            "reconcile",
            "status",
        ],
    )
    parser.add_argument("--file", type=Path)
    parser.add_argument("--actor")
    parser.add_argument("--days", type=int, help="backfill: days before now, search only, once")
    parser.add_argument("--reader", help="archive: Entra object id of the only reader")
    parser.add_argument("--confirm-production", action="store_true")


def run(args: argparse.Namespace) -> None:
    s = load_settings()
    if args.provider == "all":
        if args.operation not in {"enable", "disable", "backfill"}:
            raise ValueError("Select a single source to run or check")
        with connect(role="ci_operator") as conn:
            if not args.actor or (
                active_config(conn).mode == "production" and not args.confirm_production
            ):
                raise ValueError("Supply an actor and confirm production when applicable")
            cut = datetime.now(UTC)
            for provider in PROVIDERS if args.operation == "backfill" else ():
                since = request_backfill(
                    conn, provider, account_for(s, provider), args.actor, args.days or 0, cut
                )
                print(f"{provider}: requested from {since:%Y-%m-%d %H:%M} UTC")
            if args.operation == "backfill":
                return
            for provider in PROVIDERS:
                activate(
                    conn,
                    provider,
                    account_for(s, provider),
                    args.actor,
                    cut,
                    args.operation == "enable",
                )
        return
    account = account_for(s, args.provider)
    with connect(role="ci_operator") as conn:
        if args.operation == "status":
            print(
                conn.execute(
                    """SELECT a.enabled,a.dataset,a.activated_at,w.stream,w.through_at,w.counts
              FROM conversation_sources a JOIN source_connections c ON a.connection_id=c.id
              LEFT JOIN conversation_watermarks w USING(connection_id)
              WHERE c.provider=%s AND c.account_ref=%s""",
                    (args.provider, account),
                ).fetchall()
            )
            return
        if active_config(conn).mode == "production" and not args.confirm_production:
            raise ValueError("Use --confirm-production for production")
        if args.operation == "archive":
            if args.provider != "fireflies" or not args.actor or not args.reader:
                raise ValueError("Use fireflies with --actor, --reader and --days")
            since = request_archive(
                conn, account, args.actor, args.days or 0, args.reader, datetime.now(UTC)
            )
            print(f"fireflies archive: requested from {since:%Y-%m-%d %H:%M} UTC")
            return
        if args.operation == "backfill":
            if not args.actor:
                raise ValueError("Specify --actor")
            since = request_backfill(
                conn, args.provider, account, args.actor, args.days or 0, datetime.now(UTC)
            )
            print(f"{args.provider}: requested from {since:%Y-%m-%d %H:%M} UTC")
            return
        if args.operation in {"enable", "disable"}:
            if not args.actor:
                raise ValueError("Specify --actor")
            activate(
                conn,
                args.provider,
                account,
                args.actor,
                datetime.now(UTC),
                args.operation == "enable",
            )
            return
    print(sync(s, args.provider, args.operation, args.file))
