"""Bounded-window capture of Fireflies meetings.

List the transcripts with a meeting date in the window, keep those whose
organizer or host is an eligible Fireflies user, apply item and participant
exclusions on the listing (before any transcript text is fetched), then fetch
each one in full and store it: a ``meeting`` communication, its participants,
one ``transcript_segments`` row per sentence and the Fireflies summary. A new
version is created only when the normalized content changes, so re-running a
window stores nothing new.

Stored meetings stay ``fetched``. Screening, classification, embedding and
publication for meetings are not built yet, so nothing captured here is
searchable. Counts and ids are logged; content never is.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from collections import Counter
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg

from ci_core.db import AppRole, Connection, required
from ci_core.runtime import EligibleScope, active_config
from ci_fireflies.api import FirefliesClient, FirefliesError
from ci_fireflies.scope import require_capture_scope

log = logging.getLogger(__name__)

NORMALIZER_VERSION = "fireflies-normalizer-v1"
PROFILE = {"normalizer": NORMALIZER_VERSION}
MAX_CAPTURE_DAYS = 400
_GENERIC_SPEAKER = re.compile(r"^(speaker|unknown)\s*\d*$", re.IGNORECASE)
_SUMMARY_PARTS = (
    ("short_summary", "Summary"),
    ("overview", "Overview"),
    ("action_items", "Action items"),
    ("keywords", "Keywords"),
)


def _address(value: Any) -> str | None:
    text = str(value or "").strip().lower()
    return text if "@" in text else None


def occurred_at(transcript: dict[str, Any]) -> datetime:
    return datetime.fromtimestamp(float(transcript["date"]) / 1000, UTC)


def listed_addresses(transcript: dict[str, Any]) -> list[str]:
    """Every address the listing names: organizer, host and invited participants."""
    values = [transcript.get("organizer_email"), transcript.get("host_email")]
    values += list(transcript.get("participants") or [])
    values += [a.get("email") for a in transcript.get("meeting_attendees") or [] if a]
    return sorted({a for a in map(_address, values) if a})


def owning_scope(
    transcript: dict[str, Any], by_address: dict[str, EligibleScope]
) -> EligibleScope | None:
    """The scope a meeting is captured under: its organizer's, else its host's."""
    for key in ("organizer_email", "host_email"):
        scope = by_address.get(_address(transcript.get(key)) or "")
        if scope is not None:
            return scope
    return None


def people(transcript: dict[str, Any]) -> list[tuple[str, str, str, str | None]]:
    """(role, provider, identity, display name). Addressed people share the
    ``email`` identities mail uses, so the same person is one participant.
    A speaker is kept only when Fireflies names them; "Speaker 2" is not guessed."""
    names = {
        _address(a.get("email")): a.get("displayName") or a.get("name")
        for a in transcript.get("meeting_attendees") or []
        if a and _address(a.get("email"))
    }
    out: set[tuple[str, str, str, str | None]] = set()
    for key, role in (("organizer_email", "organizer"), ("host_email", "host")):
        address = _address(transcript.get(key))
        if address:
            out.add((role, "email", address, names.get(address)))
    for address in listed_addresses(transcript):
        out.add(("attendee", "email", address, names.get(address)))
    for speaker in transcript.get("speakers") or []:
        name = str((speaker or {}).get("name") or "").strip()
        if name and not _GENERIC_SPEAKER.match(name):
            out.add(("speaker", "fireflies", f"speaker:{name.lower()}", name))
    return sorted(out, key=lambda p: (p[2], p[0]))


def segments(
    transcript: dict[str, Any],
) -> list[tuple[int, str | None, int | None, int | None, str]]:
    """(seq, speaker label, start ms, end ms, text) per sentence, in order."""
    rows = []
    for position, sentence in enumerate(transcript.get("sentences") or []):
        text = str(sentence.get("text") or "").replace("\x00", "").strip()
        if not text:
            continue
        start, end = _ms(sentence.get("start_time")), _ms(sentence.get("end_time"))
        if start is not None and end is not None and end < start:
            end = None
        index = sentence.get("index")
        seq = int(index) if isinstance(index, int) else position
        rows.append((seq, sentence.get("speaker_name") or None, start, end, text))
    rows.sort(key=lambda r: r[0])
    # Sequence numbers must be unique; renumber if the provider repeats an index.
    if len({r[0] for r in rows}) != len(rows):
        rows = [(i, *r[1:]) for i, r in enumerate(rows)]
    return rows


def _ms(seconds: Any) -> int | None:
    try:
        return None if seconds is None else round(float(seconds) * 1000)
    except TypeError, ValueError:
        return None


def summary_text(transcript: dict[str, Any]) -> str:
    summary = transcript.get("summary") or {}
    parts = []
    for key, heading in _SUMMARY_PARTS:
        value = summary.get(key)
        if isinstance(value, list):
            value = ", ".join(str(v) for v in value if v)
        value = str(value or "").replace("\x00", "").strip()
        if value:
            parts.append(f"{heading}:\n{value}")
    return "\n\n".join(parts)


def source_revision(transcript: dict[str, Any]) -> str:
    """Hash of the normalized content; a change (edit, late summary) is a new version."""
    canonical = {
        "v": NORMALIZER_VERSION,
        "title": transcript.get("title"),
        "date": transcript.get("date"),
        "people": people(transcript),
        "segments": segments(transcript),
        "summary": summary_text(transcript),
    }
    return hashlib.sha256(
        json.dumps(canonical, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()


def excluded(conn: Connection, connection_id: str, transcript: dict[str, Any]) -> bool:
    """An item exclusion, or any listed address or its domain under a participant exclusion."""
    addresses = listed_addresses(transcript)
    domains = sorted({a.split("@", 1)[1] for a in addresses})
    return (
        conn.execute(
            "SELECT 1 FROM exclusions WHERE revoked_at IS NULL AND ("
            " (exclusion_kind = 'item' AND connection_id = %s AND native_id = %s) OR"
            " (exclusion_kind = 'participant_address' AND pattern = ANY(%s)) OR"
            " (exclusion_kind = 'participant_domain' AND pattern = ANY(%s))) LIMIT 1",
            (connection_id, transcript["id"], addresses, domains),
        ).fetchone()
        is not None
    )


def _participant(conn: Connection, provider: str, identity: str, name: str | None) -> str:
    email = identity if provider == "email" else None
    row = conn.execute(
        "INSERT INTO participants (provider, provider_identity, email_normalized, display_name)"
        " VALUES (%s, %s, %s, %s) ON CONFLICT (provider, provider_identity) DO NOTHING"
        " RETURNING id::text",
        (provider, identity, email, name),
    ).fetchone()
    if row is None:
        row = required(
            conn.execute(
                "SELECT id::text, display_name FROM participants"
                " WHERE provider = %s AND provider_identity = %s",
                (provider, identity),
            ).fetchone()
        )
        if name and row["display_name"] is None:
            conn.execute(
                "UPDATE participants SET display_name = %s WHERE id = %s AND display_name IS NULL",
                (name, row["id"]),
            )
    return str(row["id"])


def store_meeting(
    conn: Connection,
    *,
    dataset: str,
    scope: EligibleScope,
    corpus_id: str,
    transcript: dict[str, Any],
) -> str:
    """Upsert one meeting; returns 'new_version' or 'unchanged'. Caller commits."""
    minutes = transcript.get("duration")
    duration = round(float(minutes) * 60) if isinstance(minutes, (int, float)) else None
    rows = segments(transcript)
    comm = required(
        conn.execute(
            """
        INSERT INTO communications (dataset_key, connection_id, native_id, kind, corpus_id, title,
                                    occurred_at, duration_seconds, source_url, provider_attributes)
        VALUES (%s, %s, %s, 'meeting', %s, %s, %s, %s, %s, %s::jsonb)
        ON CONFLICT (dataset_key, connection_id, native_id) DO UPDATE
           SET title = EXCLUDED.title, source_url = EXCLUDED.source_url,
               duration_seconds = EXCLUDED.duration_seconds,
               provider_attributes = EXCLUDED.provider_attributes, last_seen_at = now()
        RETURNING id::text
        """,
            (
                dataset,
                scope.connection_id,
                transcript["id"],
                corpus_id,
                transcript.get("title"),
                occurred_at(transcript),
                duration,
                transcript.get("transcript_url"),
                json.dumps(
                    {"sentence_count": len(rows), "has_summary": bool(summary_text(transcript))}
                ),
            ),
        ).fetchone()
    )["id"]
    conn.execute(
        "INSERT INTO communication_scopes (communication_id, scope_id) VALUES (%s, %s)"
        " ON CONFLICT (communication_id, scope_id) DO UPDATE SET last_seen_at = now()",
        (comm, scope.scope_id),
    )
    by_speaker: dict[str, str] = {}
    for role, provider, identity, name in people(transcript):
        pid = _participant(conn, provider, identity, name)
        if role == "speaker" and name:
            by_speaker[name] = pid
        conn.execute(
            "INSERT INTO communication_participants (communication_id, participant_id, role)"
            " VALUES (%s, %s, %s) ON CONFLICT DO NOTHING",
            (comm, pid, role),
        )

    revision = source_revision(transcript)
    profile_json = json.dumps(PROFILE, sort_keys=True)
    if conn.execute(
        "SELECT 1 FROM communication_versions WHERE communication_id = %s"
        " AND source_revision = %s AND profile = %s::jsonb",
        (comm, revision, profile_json),
    ).fetchone():
        return "unchanged"
    version = required(
        conn.execute(
            "INSERT INTO communication_versions (communication_id, version_no, source_revision,"
            " profile) VALUES (%s, (SELECT coalesce(max(version_no), 0) + 1"
            " FROM communication_versions WHERE communication_id = %s), %s, %s::jsonb)"
            " RETURNING id::text",
            (comm, comm, revision, profile_json),
        ).fetchone()
    )["id"]
    with conn.cursor() as cur:
        cur.executemany(
            "INSERT INTO transcript_segments (version_id, seq, speaker_label, participant_id,"
            " start_ms, end_ms, text) VALUES (%s, %s, %s, %s, %s, %s, %s)",
            [
                (version, seq, label, by_speaker.get(label or ""), start, end, text)
                for seq, label, start, end, text in rows
            ],
        )
    summary = summary_text(transcript)
    if summary:
        conn.execute(
            "INSERT INTO version_texts (version_id, text_kind, ref, content, sha256)"
            " VALUES (%s, 'provider_summary', 'summary', %s, %s)",
            (version, summary, hashlib.sha256(summary.encode()).hexdigest()),
        )
    return "new_version"


def capture_window(
    connect: Callable[[AppRole | None], Connection],
    client: FirefliesClient,
    *,
    since: datetime,
    until: datetime | None = None,
) -> Counter[str]:
    """Capture every in-scope meeting dated in [since, until). Fails closed on a
    paused mode, a disabled provider or an empty scope. Returns counts by outcome."""
    until = until or datetime.now(UTC)
    if not timedelta(0) < until - since <= timedelta(days=MAX_CAPTURE_DAYS):
        raise ValueError(f"a window must be more than 0 and at most {MAX_CAPTURE_DAYS} days")
    counts: Counter[str] = Counter()
    with connect("ci_ingest") as conn:
        config = active_config(conn)
        scopes = require_capture_scope(conn)
        dataset = config.dataset or ""
        by_address = {s.address: s for s in scopes}
        corpus = {
            r["id"]: r["corpus_id"]
            for r in conn.execute(
                "SELECT id::text, corpus_id::text FROM source_scopes WHERE id = ANY(%s::uuid[])",
                ([s.scope_id for s in scopes],),
            ).fetchall()
        }
        conn.commit()
        try:
            for listed in client.list_transcripts(since=since, until=until):
                counts["listed"] += 1
                scope = owning_scope(listed, by_address)
                if scope is None:
                    counts["out_of_scope"] += 1
                    continue
                if excluded(conn, scope.connection_id, listed):
                    counts["excluded_participant_or_item"] += 1
                    continue
                try:
                    transcript = client.get_transcript(listed["id"])
                except FirefliesError as exc:
                    counts[f"error_{type(exc).__name__}"] += 1
                    continue
                # The full record can name people the listing did not.
                if owning_scope(transcript, by_address) is None or excluded(
                    conn, scope.connection_id, transcript
                ):
                    counts["excluded_participant_or_item"] += 1
                    continue
                try:
                    outcome = store_meeting(
                        conn,
                        dataset=dataset,
                        scope=scope,
                        corpus_id=corpus[scope.scope_id],
                        transcript=transcript,
                    )
                    conn.commit()
                except psycopg.Error as exc:  # one meeting must not fail the whole capture
                    conn.rollback()
                    counts[f"error_db_{type(exc).__name__}"] += 1
                    log.warning("meeting not stored: %s", type(exc).__name__)
                    continue
                counts[outcome] += 1
        except FirefliesError as exc:  # the listing failed; what was stored stays
            counts[f"listing_stopped_{type(exc).__name__}"] += 1
            log.warning("fireflies listing stopped: %s", type(exc).__name__)
    log.info("fireflies capture: %s", dict(counts))
    return counts
