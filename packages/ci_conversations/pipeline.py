"""One publication transaction per item, using the email safety and vector backends."""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any

from ci_conversations.evidence import facts
from ci_core.db import Connection, required
from ci_email.process import (
    CLASSIFY_BODY_CHARS,
    Backends,
    _classify,
    _not_published,
    _store_classification,
    _withdraw_prior,
)
from ci_processing.chunking import chunk_text
from ci_processing.classification import POLICY_VERSION, ClassificationInput, ClassificationResult
from ci_processing.embedding import Embedder
from ci_processing.policy import Disposition, Outcome, classification_outcome, screening_gate
from ci_processing.redaction import Redactor, mask_credentials
from ci_processing.screening import Screener
from ci_processing.usage import Meter


@dataclass(frozen=True)
class MeetingBackends:
    """Indexing-only clients for historical meetings and provider recaps."""

    screener: Screener
    redactor: Redactor | None
    embedder: Embedder
    meter: Meter | None = None


@dataclass(frozen=True)
class Line:
    text: str
    speaker: str = ""
    start_ms: int | None = None
    end_ms: int | None = None


@dataclass(frozen=True)
class Item:
    native_id: str
    kind: str
    scope_kind: str
    scope: str
    label: str
    occurred: datetime
    modified: datetime
    title: str
    people: tuple[str, ...]
    complete: bool
    lines: tuple[Line, ...]
    deleted: bool = False
    historical: bool = False
    notes: tuple[str, ...] = ()
    details: dict[str, Any] = field(default_factory=dict)
    media: tuple[str, ...] = field(default=(), repr=False, compare=False)


def sha(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def source(conn: Connection, provider: str, account: str) -> dict[str, Any]:
    row = conn.execute(
        """SELECT a.*,s.provider FROM conversation_sources a
        JOIN source_connections s ON a.connection_id=s.id
        JOIN runtime_config r ON r.is_active AND s.provider=ANY(r.enabled_providers)
        WHERE s.provider=%s AND s.account_ref=%s AND a.dataset=ci.active_dataset()
        AND a.enabled AND s.enabled""",
        (provider, account),
    ).fetchone()
    if not row:
        raise ValueError("Source is disabled or unapproved for this dataset")
    return row


def history_start(src: dict[str, Any]) -> datetime:
    """The oldest original time accepted: 30 days before activation, or an operator's backfill."""
    since: datetime | None = src.get("history_since")
    first: datetime = src["activated_at"] - timedelta(days=30)
    return since or first


def _prepare(
    conn: Connection,
    backends: Backends | MeetingBackends,
    job: dict[str, Any],
    parts: list[str],
    *,
    search_only: bool,
    meeting_start: int | None = None,
    medium: str = "chat_message",
    participants: tuple[str, ...] = (),
) -> tuple[list[str], ClassificationResult | None, Outcome]:
    # Screen every window before the first model or embedding request.
    for text in parts:
        result = backends.screener.screen(text)
        for check in result.checks:
            conn.execute(
                """INSERT INTO policy_decisions
              (version_id,check_name,decision,reason_code,policy_version,service_ref)
              VALUES (%s,%s,%s,%s,%s,%s)""",
                (
                    job["version_id"],
                    check.check_name,
                    check.decision.value,
                    check.reason_code,
                    POLICY_VERSION,
                    check.service_ref,
                ),
            )
        blocked = screening_gate(result)
        if blocked:
            return [], None, blocked
    if backends.redactor:
        parts = list(backends.redactor.redact(parts).texts)
    if (
        not backends.redactor
        and (search_only or meeting_start is not None)
        and any(mask_credentials(text)[1] for text in parts)
    ):
        return [], None, Outcome(Disposition.RESTRICTED, ("credentials",))
    if search_only:
        return parts, None, Outcome(Disposition.INDEX)
    if isinstance(backends, MeetingBackends):
        raise ValueError("Classification is required for this source")
    results = []
    final = Outcome(Disposition.INDEX)
    inputs = parts[1:]
    if meeting_start is not None:
        # Use the provider notes together, or the transcript if notes are absent.
        # Chunk only unusually long inputs, at the same budget as email.
        inputs = []
        for piece in parts[1 + meeting_start :]:
            if inputs and len(inputs[-1]) + len(piece) < CLASSIFY_BODY_CHARS:
                inputs[-1] += "\n" + piece
            else:
                inputs.append(piece)
    for part in inputs:
        item = ClassificationInput(
            subject=parts[0],
            body_text=part,
            sent=job["occurred_at"].isoformat(),
            medium=medium,
            to=participants,
        )
        if meeting_start is not None:
            # Serialize concurrent owner copies before looking up prior classifications.
            conn.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(%s,745005))", (item.sha256(),)
            )
            answer, _ = _classify(conn, backends, item)
        else:
            answer = backends.classifier.classify(item)
        outcome = classification_outcome(answer, mask_sensitive=backends.redactor is not None)
        if not outcome.disposition.embedded:
            return [], answer, outcome
        if outcome.disposition == Disposition.REVIEW:
            final = outcome
        results.append(answer)
    primary = next((r for r in results if "project_risk" in r.yes_labels()), results[0])
    action = next(
        (
            r
            for r in results
            if r.action_text and r.yes_labels() & {"action_required", "approval_required"}
        ),
        primary,
    )
    scores = {
        k: max((p for r in results if (p := r.probabilities.get(k)) is not None), default=None)
        for k in primary.probabilities
    }
    return (
        parts,
        replace(
            primary,
            probabilities=scores,
            input_sha256=primary.input_sha256
            if meeting_start is not None and len(results) == 1
            else sha(json.dumps(parts)),
            action_text=action.action_text,
            action_for=action.action_for,
            due_text=action.due_text,
            properties=tuple(dict.fromkeys(p for r in results for p in r.properties)),
        ),
        final,
    )


def windows(lines: tuple[Line, ...]) -> list[Line]:
    out: list[Line] = []
    for line in lines:
        if not line.text.strip():
            continue
        for text in chunk_text((line.speaker + ": " if line.speaker else "") + line.text):
            if out and len(out[-1].text) + len(text) < 1400:
                out[-1] = replace(out[-1], text=out[-1].text + "\n" + text, end_ms=line.end_ms)
            else:
                out.append(Line(text, "", line.start_ms, line.end_ms))
    return out


def _meeting_key(item: Item) -> str | None:
    # No title-only, keyword or fuzzy matching. Recurring meetings stay distinct.
    if not any(line.text.strip() for line in item.lines):
        return None
    return sha(
        json.dumps(
            [
                item.occurred.astimezone(UTC).isoformat(),
                item.title,
                [
                    (line.speaker, " ".join(line.text.split()))
                    for line in item.lines
                    if line.text.strip()
                ],
            ]
        )
    )


def _meeting_vectors(
    conn: Connection, embedder: Embedder, cid: Any, occurred: datetime, inputs: list[str]
) -> list[str]:
    """Reuse identical screened inputs from the same account, start time and model."""
    hashes = [sha(t) for t in inputs]
    # Distinct owners' webhooks can race. Wait for a concurrent copy to commit
    # before looking up vectors, just as the native-ID upsert does for retries.
    conn.execute(
        "SELECT pg_advisory_xact_lock(hashtextextended(%s,745004))",
        (f"meeting/{cid}/{occurred.astimezone(UTC).isoformat()}",),
    )
    existing = {
        r["hash"]: r["vec"]
        for r in conn.execute(
            """SELECT k.embedding_input_sha256 AS hash,k.embedding::text AS vec
            FROM communications c JOIN chunks k ON k.version_id=c.active_version_id
            WHERE c.connection_id=%s AND c.dataset_key=ci.active_dataset()
              AND c.kind='meeting' AND c.occurred_at=%s AND c.lifecycle_state='active'
              AND k.embedding_model=%s AND k.embedding_input_sha256=ANY(%s)""",
            (cid, occurred, embedder.model, hashes),
        ).fetchall()
    }
    missing = {h: t for h, t in zip(hashes, inputs, strict=True) if h not in existing}
    if missing:
        vectors = embedder.embed(list(missing.values()))
        existing.update((h, str(v)) for h, v in zip(missing, vectors, strict=True))
    return [existing[h] for h in hashes]


def ingest(
    conn: Connection, backends: Backends | MeetingBackends, provider: str, account: str, item: Item
) -> str:
    """Caller commits on success. Do not advance any provider cursor on an exception."""
    src = source(conn, provider, account)
    dataset, cid, cut = src["dataset"], src["connection_id"], src["activated_at"]
    if item.occurred < history_start(src) or (item.historical and item.occurred >= cut):
        return "outside_window"
    if not item.native_id or not item.scope or item.modified.tzinfo is None:
        raise ValueError("Missing source identity or time")
    people = sorted({p.strip().lower() for p in item.people if p and "@" in p})
    if conn.execute(
        """SELECT 1 FROM exclusions WHERE revoked_at IS NULL AND
       ((exclusion_kind='item' AND connection_id=%s AND native_id=%s)
        OR (exclusion_kind='participant_address' AND pattern=ANY(%s))
        OR (exclusion_kind='participant_domain' AND pattern=ANY(%s)))
       UNION ALL SELECT 1 FROM tombstones WHERE dataset_key=%s AND connection_id=%s
        AND native_id=%s""",
        (
            cid,
            item.native_id,
            people,
            [p.split("@")[-1] for p in people],
            dataset,
            cid,
            item.native_id,
        ),
    ).fetchone():
        return "excluded"
    sid = required(
        conn.execute(
            "SELECT ci.enroll_container(%s,%s,%s,%s) AS sid",
            (cid, item.scope_kind, item.scope, item.label),
        ).fetchone()
    )["sid"]
    if not sid:
        return "excluded"
    if item.scope_kind == "teams_channel":
        # A freshly granted metadata role can take time to reach the cached
        # identity token. Retain the last verified channel label until then.
        if item.details.get("room"):
            conn.execute(
                """UPDATE source_scopes SET display_label=%s
                   WHERE id=%s AND display_label IS DISTINCT FROM %s""",
                (item.details["room"], sid, item.details["room"]),
            )
        elif item.details:
            label = required(
                conn.execute(
                    "SELECT display_label FROM source_scopes WHERE id=%s", (sid,)
                ).fetchone()
            )["display_label"]
            if label and label != item.scope:
                item = replace(item, details={**item.details, "room": label})
    row = required(
        conn.execute(
            """INSERT INTO communications
      (dataset_key,connection_id,native_id,kind,corpus_id,occurred_at)
      VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT(dataset_key,connection_id,native_id)
      DO UPDATE SET last_seen_at=now() RETURNING id,occurred_at,lifecycle_state""",
            (dataset, cid, item.native_id, item.kind, src["corpus_id"], item.occurred),
        ).fetchone()
    )
    mid = row["id"]
    if row["lifecycle_state"] != "active":
        return "withdrawn"
    previous = conn.execute(
        """SELECT v.id,v.version_no,v.source_revision,cv.modified_at
      FROM communication_versions v LEFT JOIN conversation_versions cv ON cv.version_id=v.id
      WHERE v.communication_id=%s ORDER BY v.version_no DESC LIMIT 1""",
        (mid,),
    ).fetchone()
    if previous and previous["modified_at"] and previous["modified_at"] > item.modified:
        return "stale"
    if item.deleted:
        conn.execute(
            "UPDATE communications SET lifecycle_state='deleted_at_source',"
            "active_version_id=NULL WHERE id=%s",
            (mid,),
        )
        return "deleted"
    meeting = provider == "fireflies"
    classify_meeting = (
        meeting
        and isinstance(backends, Backends)
        and not item.historical
        and row["occurred_at"] >= cut
        and item.occurred >= cut
    )
    canonical = {**asdict(item), "modified": None, "historical": False}
    # Display metadata may improve on a replay. Refresh it without spending
    # another embedding or emitting a second project signal.
    canonical.pop("details")
    canonical.pop("media")
    if meeting:
        canonical["people"] = sorted(set(item.people))
        canonical["embedding_model"] = backends.embedder.model
        canonical["profile"] = "fireflies-labels-v1" if classify_meeting else "fireflies-search-v1"
    else:
        # Preserve the existing Teams and Dialpad deduplication keys.
        canonical.pop("notes")
    revision = sha(json.dumps(canonical, sort_keys=True, default=str))
    if previous and previous["source_revision"] == revision:
        if previous["modified_at"] and previous["modified_at"] < item.modified:
            conn.execute(
                "UPDATE conversation_versions SET modified_at=%s WHERE version_id=%s",
                (item.modified, previous["id"]),
            )
        if item.details:
            conn.execute(
                """UPDATE conversation_versions SET details=%s::jsonb
                WHERE version_id=%s AND details IS DISTINCT FROM %s::jsonb""",
                (json.dumps(item.details), previous["id"], json.dumps(item.details)),
            )
        return "unchanged"
    pieces = windows(item.lines)
    summary_start = len(pieces)
    if meeting:
        pieces.extend(Line(text) for note in item.notes for text in chunk_text(note))
    has_notes = len(pieces) > summary_start and (
        not summary_start or any(n.strip() and not n.startswith("Keywords\n") for n in item.notes)
    )
    no = previous["version_no"] + 1 if previous else 1
    vid = required(
        conn.execute(
            """INSERT INTO communication_versions
      (communication_id,version_no,source_revision,profile)
      VALUES(%s,%s,%s,%s) RETURNING id""",
            (mid, no, revision, json.dumps({"normalizer": "conversation-v1", "revision": no})),
        ).fetchone()
    )["id"]
    job = {"communication_id": mid, "version_id": vid, "occurred_at": row["occurred_at"]}
    conn.execute("DELETE FROM communication_scopes WHERE communication_id=%s", (mid,))
    conn.execute(
        "INSERT INTO communication_scopes(communication_id,scope_id) VALUES(%s,%s)", (mid, sid)
    )
    conn.execute("DELETE FROM communication_participants WHERE communication_id=%s", (mid,))
    for person in people:
        pid = required(
            conn.execute(
                """INSERT INTO participants
            (provider,provider_identity,email_normalized) VALUES ('email',%s,%s)
            ON CONFLICT(provider,provider_identity) DO UPDATE
            SET email_normalized=excluded.email_normalized RETURNING id""",
                (person, person),
            ).fetchone()
        )["id"]
        conn.execute("INSERT INTO communication_participants VALUES(%s,%s,'attendee')", (mid, pid))
    parts, answer, outcome = (
        _prepare(
            conn,
            backends,
            job,
            [item.title[:500], *[p.text for p in pieces]],
            meeting_start=(summary_start if has_notes else 0) if classify_meeting else None,
            medium=item.kind,
            participants=tuple(people) if len(people) <= 50 else (),
            search_only=(meeting and not classify_meeting)
            or bool(item.details.get("file_only"))
            or item.historical
            or row["occurred_at"] < cut,
        )
        if pieces
        else ([], None, Outcome(Disposition.HELD, ("no_text",)))
    )
    if answer and parts and meeting and has_notes:
        # Keep Fireflies' original recap. No second summary in search or the reader.
        answer = replace(answer, summary=parts[1 + summary_start][:1000])
    if answer:
        _store_classification(conn, str(vid), answer, outcome, None)
    evidence_parts = parts.copy()
    if outcome.disposition.embedded:
        generated_start = len(pieces)
        if answer and answer.summary and not (meeting and has_notes):
            for text in chunk_text(answer.summary):
                pieces.append(Line(text))
                parts.append(text)
        inputs = [parts[0] + "\n" + t for t in parts[1:]]
        vectors = (
            _meeting_vectors(conn, backends.embedder, cid, row["occurred_at"], inputs)
            if meeting
            else backends.embedder.embed(inputs)
        )
        transcript = item.kind in {"call", "meeting"}
        for i, (p, text, vector) in enumerate(zip(pieces, parts[1:], vectors, strict=True)):
            summary = i >= summary_start
            if transcript and not summary:
                conn.execute(
                    """INSERT INTO transcript_segments
                    (version_id,seq,start_ms,end_ms,text) VALUES (%s,%s,%s,%s,%s)""",
                    (vid, i, p.start_ms, p.end_ms, text),
                )
            conn.execute(
                """INSERT INTO chunks(version_id,communication_id,chunk_kind,seq,
               display_text,embedding_input_sha256,embedding_model,embedding,source_ref,
               start_ms,end_ms) VALUES(%s,%s,%s,%s,%s,%s,%s,%s::vector,%s,%s,%s)""",
                (
                    vid,
                    mid,
                    "provider_summary"
                    if summary
                    else "transcript_window"
                    if transcript
                    else "chat_context",
                    i,
                    text,
                    sha(inputs[i]),
                    backends.embedder.model,
                    str(vector),
                    "ai_summary" if i >= generated_start else str(i),
                    p.start_ms,
                    p.end_ms,
                ),
            )
    # Serialize only the publication edge. A cursor can never skip a late commit.
    conn.execute("SELECT pg_advisory_xact_lock(745002)")
    source(conn, provider, account)
    live = (
        (not meeting or classify_meeting)
        and not item.details.get("file_only")
        and row["occurred_at"] >= cut
        and item.occurred >= cut
        and not item.historical
        and outcome.disposition == Disposition.INDEX
    )
    event = (
        facts(evidence_parts, answer, speech=summary_start if meeting else None)
        if live and answer
        else None
    )
    conn.execute(
        """INSERT INTO conversation_versions
        (version_id,scope_id,roster_complete,modified_at,actionable,facts,meeting_key,details)
        VALUES(%s,%s,%s,%s,%s,%s,%s,%s)""",
        (
            vid,
            sid,
            item.complete and len(people) == len(set(item.people)),
            item.modified,
            live,
            json.dumps(event) if event else None,
            _meeting_key(item) if meeting else None,
            json.dumps(item.details),
        ),
    )
    if not outcome.disposition.embedded:
        return _not_published(conn, job, outcome).value
    _withdraw_prior(conn, job)
    conn.execute(
        "UPDATE communication_versions SET processing_state='published',"
        "published_at=now() WHERE id=%s",
        (vid,),
    )
    conn.execute(
        "UPDATE communications SET active_version_id=%s,title=%s WHERE id=%s", (vid, parts[0], mid)
    )
    return "live" if live or classify_meeting else "search_only"
