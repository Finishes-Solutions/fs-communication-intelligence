"""Process captured email versions: extract, screen, classify, chunk, embed, publish.

Workers claim ``fetched`` versions with ``FOR UPDATE SKIP LOCKED`` and finish
each one in a single transaction, so a crash leaves the version ``fetched``
and another run picks it up. Publication follows docs/DATABASE.md section 4:
the new version becomes ``published``, the prior one ``superseded``, and
``communications.active_version_id`` moves, all at once. A version that is not
published also withdraws any previously published version of the same
message.

Obvious bulk and automated mail is skipped first, before any paid step
(ci_processing.prefilter). Screening runs before classification; restricted
and held content is never classified by AI, embedded or published.
Classification of identical content is reused across mailbox copies. Logs carry
ids, counts and codes only.
"""

from __future__ import annotations

import hashlib
import json
import logging
import threading
import time
from collections import Counter
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any

import httpx
import psycopg

from ci_core.db import Connection, required
from ci_email import knowledge_store
from ci_email.graph import GraphClient, GraphError
from ci_email.review_examples import ReviewCache, pick_examples
from ci_processing.azure import AzureServiceError
from ci_processing.chunking import chunk_text
from ci_processing.classification import (
    LABELS,
    POLICY_VERSION,
    ClassificationInput,
    ClassificationResult,
    Classifier,
    KnownName,
    with_known_names,
)
from ci_processing.embedding import Embedder
from ci_processing.extraction import (
    EXTRACTOR_VERSION,
    Extraction,
    ExtractionStatus,
    clean_text,
    extract,
    is_signature_image,
)
from ci_processing.knowledge import Knowledge, LearnedName
from ci_processing.originals import OriginalStore, OriginalStoreError
from ci_processing.policy import Disposition, Outcome, classification_outcome, screening_gate
from ci_processing.prefilter import OPERATOR_RULE, PREFILTER_VERSION, bulk_skip_reason
from ci_processing.redaction import RedactionUnavailable, Redactor
from ci_processing.routing import ROUTING_VERSION, PersonProfile, PersonRouter, rule_out
from ci_processing.screening import DISABLED, Screener
from ci_processing.usage import Meter, UsageRow

log = logging.getLogger(__name__)

BODY_CAP = 30_000  # characters screened and indexed from a body
ATTACHMENT_CAP = 60_000  # per attachment
CLASSIFY_BODY_CHARS = 12_000
CLASSIFY_ATTACHMENT_CHARS = 3_000
CLASSIFY_MAX_ATTACHMENTS = 5


@dataclass
class Backends:
    screener: Screener
    classifier: Classifier
    embedder: Embedder
    graph: GraphClient | None = None
    extraction_enabled: bool = False
    attachment_max_bytes: int = 50 * 1024 * 1024
    originals: OriginalStore | None = None  # keep original files (CLAUDE.md section 3a)
    router: PersonRouter | None = None  # step 2 of action items (ci_processing.routing)
    # Set: mask sensitive numbers and credentials (SENSITIVE_DATA_POLICY=mask).
    # None: restrict messages that contain them instead.
    redactor: Redactor | None = None
    meter: Meter | None = None  # paid calls by the adapters above (ci_processing.usage)
    # Masking turned off in the admin console (testing only; redactor is then None):
    # sensitive mail is restricted on the classifier's labels instead of masked.
    masking_disabled: bool = False
    # Skip obvious bulk and automated mail before any paid step (ci_processing.prefilter).
    prefilter: bool = False
    prefilter_allow_domains: frozenset[str] = frozenset()
    # Names learned from earlier mail, shown to the classifier (ci_email.knowledge_store).
    learned: knowledge_store.LearnedCache = field(default_factory=knowledge_store.LearnedCache)
    # Reviewed emails shown to the classifier as examples (ci_email.review_examples);
    # how many per call comes from ops_settings.review_examples, 0 = none.
    review_examples: int = 0
    reviews: ReviewCache = field(default_factory=ReviewCache)


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _claim(conn: Connection) -> dict[str, Any] | None:
    return conn.execute(
        """
        SELECT v.id::text AS version_id, c.id::text AS communication_id, c.native_id,
               c.title, c.occurred_at, s.native_scope_id AS mailbox_native_id,
               m.primary_smtp_address AS mailbox_address
        FROM communication_versions v
        JOIN communications c ON c.id = v.communication_id
        JOIN email_messages em ON em.communication_id = c.id
        JOIN source_scopes s ON s.id = em.mailbox_scope_id
        JOIN email_mailboxes m ON m.scope_id = s.id
        WHERE v.processing_state = 'fetched' AND c.dataset_key = ci.active_dataset()
        ORDER BY v.created_at
        FOR UPDATE OF v SKIP LOCKED
        LIMIT 1
        """
    ).fetchone()


def _extract_attachments(conn: Connection, job: dict[str, Any], backends: Backends) -> None:
    rows = conn.execute(
        "SELECT native_attachment_id, name, content_type, size_bytes, is_inline"
        " FROM email_attachments WHERE version_id = %s AND extraction_status = 'not_attempted'",
        (job["version_id"],),
    ).fetchall()
    for a in rows:
        result: Extraction
        digest: str | None = None
        stored = False
        if is_signature_image(a["name"], a["content_type"], a["size_bytes"], a["is_inline"]):
            result = Extraction(ExtractionStatus.SKIPPED)  # never downloaded or kept
        elif a["size_bytes"] > backends.attachment_max_bytes:
            result = Extraction(ExtractionStatus.TOO_LARGE)
        else:
            assert backends.graph is not None  # noqa: S101 - guarded by extraction_enabled
            try:
                data = backends.graph.get_attachment_bytes(
                    job["mailbox_native_id"], job["native_id"], a["native_attachment_id"]
                )
            except GraphError:
                result = Extraction(ExtractionStatus.FAILED)
            else:
                digest = hashlib.sha256(data).hexdigest()
                stored = _store_original(conn, backends, digest, data, a["content_type"])
                # The same file read before. "Unsupported" counts only from the current
                # extractor: an older one may not have read the type (ZIPs before v2).
                reused = conn.execute(
                    "SELECT a.extraction_status, t.content FROM email_attachments a"
                    " LEFT JOIN version_texts t ON t.version_id = a.version_id"
                    "  AND t.text_kind = 'attachment' AND t.ref = a.native_attachment_id"
                    " WHERE a.sha256 = %s AND (a.extraction_status IN ('extracted', 'no_text')"
                    "  OR (a.extraction_status = 'unsupported' AND a.extractor = %s)) LIMIT 1",
                    (digest, EXTRACTOR_VERSION),
                ).fetchone()
                if reused:
                    result = Extraction(
                        ExtractionStatus(reused["extraction_status"]), reused["content"] or ""
                    )
                else:
                    result = extract(
                        a["name"], a["content_type"], data, max_bytes=backends.attachment_max_bytes
                    )
        conn.execute(
            "UPDATE email_attachments SET extraction_status = %s, sha256 = %s, extractor = %s,"
            " extracted_chars = %s, original_stored_at = CASE WHEN %s THEN now() END"
            " WHERE version_id = %s AND native_attachment_id = %s",
            (
                result.status.value,
                digest,
                EXTRACTOR_VERSION,
                len(result.text) or None,
                stored,
                job["version_id"],
                a["native_attachment_id"],
            ),
        )
        if result.status is ExtractionStatus.EXTRACTED and result.text:
            text = clean_text(result.text)[:ATTACHMENT_CAP]
            conn.execute(
                "INSERT INTO version_texts (version_id, text_kind, ref, content, sha256, truncated)"
                " VALUES (%s, 'attachment', %s, %s, %s, %s) ON CONFLICT DO NOTHING",
                (
                    job["version_id"],
                    a["native_attachment_id"],
                    text,
                    _sha(text),
                    result.truncated or len(result.text) > ATTACHMENT_CAP,
                ),
            )


def _store_original(
    conn: Connection, backends: Backends, digest: str, data: bytes, content_type: str | None
) -> bool:
    """Keep the original file once per distinct content. A store failure never fails the
    message: the file is retried by :func:`store_missing_originals`."""
    if backends.originals is None:
        return False
    if conn.execute(
        "SELECT 1 FROM email_attachments WHERE sha256 = %s AND original_stored_at IS NOT NULL"
        " LIMIT 1",
        (digest,),
    ).fetchone():
        return True
    try:
        backends.originals.put(digest, data, content_type)
    except (OriginalStoreError, httpx.HTTPError) as exc:
        log.warning("original not stored: %s", type(exc).__name__)
        return False
    return True


# Original files that cannot be downloaded (migration 0036): a permanent reason
# stops the retries; any other is retried after 2, 4, 8 and 16 hours, then left.
PERMANENT_DOWNLOAD_FAILURES = ("ItemNotFound", "MailboxAccessDenied", "MailboxNotFound")
MAX_ORIGINAL_ATTEMPTS = 5
_PERMANENT_SQL = ", ".join(f"'{r}'" for r in PERMANENT_DOWNLOAD_FAILURES)
_RETRY_DUE = (
    f" AND a.original_attempts < {MAX_ORIGINAL_ATTEMPTS}"
    " AND (a.original_fail_reason IS NULL"
    f"      OR a.original_fail_reason NOT IN ({_PERMANENT_SQL}))"
    " AND (a.original_failed_at IS NULL"
    "      OR a.original_failed_at < now() - interval '1 hour' * power(2, a.original_attempts))"
)


def _retries_tracked(conn: Connection) -> bool:
    """True once migration 0036 is applied (failed downloads are recorded)."""
    row = conn.execute(
        "SELECT EXISTS (SELECT 1 FROM information_schema.columns WHERE table_schema = 'ci'"
        " AND table_name = 'email_attachments' AND column_name = 'original_attempts') AS ok"
    ).fetchone()
    return bool(row and row["ok"])


def store_missing_originals(
    connect: Callable[[], Connection], backends: Backends, limit: int = 100
) -> Counter[str]:
    """Store originals for published messages processed before storage was on (or
    whose upload failed). Bounded per call; signature images and oversized files are skipped."""
    counts: Counter[str] = Counter()
    if backends.originals is None or backends.graph is None:
        return counts
    with connect() as conn:
        tracked = _retries_tracked(conn)
        retry = _RETRY_DUE if tracked else ""
        rows = conn.execute(
            f"""
            SELECT a.version_id::text, a.native_attachment_id, a.content_type, a.sha256,
                   c.native_id, s.native_scope_id
            FROM email_attachments a
            JOIN communication_versions v ON v.id = a.version_id
            JOIN communications c ON c.id = v.communication_id
            JOIN email_messages em ON em.communication_id = c.id
            JOIN source_scopes s ON s.id = em.mailbox_scope_id
            WHERE a.original_stored_at IS NULL AND v.processing_state = 'published'
              AND a.extraction_status <> 'not_attempted' AND a.size_bytes <= %s
              AND a.extraction_status <> 'skipped'
              -- Over the size limit when processed: left as it was, even if the limit was
              -- raised since (50 MB from 2026-11-18 applies to new mail only, Matthew).
              AND a.extraction_status <> 'too_large'
              {retry}
            ORDER BY random() LIMIT %s
            """,  # noqa: S608 - retry is built from constants
            (backends.attachment_max_bytes, limit),
        ).fetchall()
        conn.commit()
        for r in rows:
            known = (
                r["sha256"]
                and conn.execute(
                    "SELECT 1 FROM email_attachments WHERE sha256 = %s"
                    " AND original_stored_at IS NOT NULL LIMIT 1",
                    (r["sha256"],),
                ).fetchone()
            )
            if not known:
                try:
                    data = backends.graph.get_attachment_bytes(
                        r["native_scope_id"], r["native_id"], r["native_attachment_id"]
                    )
                except GraphError as exc:
                    reason = type(exc).__name__
                    counts["original_download_failed"] += 1
                    counts[f"original_download_failed:{reason}"] += 1
                    if tracked:
                        conn.execute(
                            "UPDATE email_attachments SET original_attempts ="
                            " original_attempts + 1, original_failed_at = now(),"
                            " original_fail_reason = %s"
                            " WHERE version_id = %s AND native_attachment_id = %s",
                            (reason, r["version_id"], r["native_attachment_id"]),
                        )
                        conn.commit()
                    continue
                digest = hashlib.sha256(data).hexdigest()
                if not _store_original(conn, backends, digest, data, r["content_type"]):
                    counts["original_store_failed"] += 1
                    continue
                conn.execute(
                    "UPDATE email_attachments SET sha256 = %s WHERE version_id = %s"
                    " AND native_attachment_id = %s",
                    (digest, r["version_id"], r["native_attachment_id"]),
                )
            conn.execute(
                "UPDATE email_attachments SET original_stored_at = now() WHERE version_id = %s"
                " AND native_attachment_id = %s",
                (r["version_id"], r["native_attachment_id"]),
            )
            conn.commit()
            counts["originals_backfilled"] += 1
    return counts


def _texts(conn: Connection, version_id: str) -> tuple[str, list[dict[str, Any]]]:
    rows = conn.execute(
        "SELECT t.text_kind, t.ref, t.content, a.name FROM version_texts t"
        " LEFT JOIN email_attachments a ON a.version_id = t.version_id"
        "  AND a.native_attachment_id = t.ref"
        " WHERE t.version_id = %s ORDER BY t.text_kind DESC, t.ref",
        (version_id,),
    ).fetchall()
    body = next((r["content"] for r in rows if r["text_kind"] == "email_body"), "")
    return body[:BODY_CAP], [r for r in rows if r["text_kind"] == "attachment"]


def _participants(conn: Connection, communication_id: str) -> dict[str, list[str]]:
    rows = conn.execute(
        "SELECT cp.role, p.email_normalized FROM communication_participants cp"
        " JOIN participants p ON p.id = cp.participant_id WHERE cp.communication_id = %s"
        " ORDER BY p.email_normalized",
        (communication_id,),
    ).fetchall()
    out: dict[str, list[str]] = {}
    for r in rows:
        out.setdefault(r["role"], []).append(r["email_normalized"])
    return out


def known_names(conn: Connection) -> list[KnownName]:
    """The administrator's canonical property/entity names (``ci names``), if any."""
    return [
        KnownName(r["kind"], r["canonical"], tuple(r["aliases"]))
        for r in conn.execute(
            "SELECT kind, canonical, aliases FROM known_names ORDER BY kind, lower(canonical)"
        ).fetchall()
    ]


def _classify(
    conn: Connection, backends: Backends, item: ClassificationInput
) -> tuple[ClassificationResult, int | None]:
    """Classify (or reuse an identical copy's result); names are mapped to canonical."""
    known = known_names(conn)
    result, reused_from = _classify_raw(conn, backends, item, known)
    return with_known_names(result, known), reused_from


def _classify_raw(
    conn: Connection, backends: Backends, item: ClassificationInput, known: list[KnownName]
) -> tuple[ClassificationResult, int | None]:
    model = getattr(backends.classifier, "model", type(backends.classifier).__name__)
    prior = conn.execute(
        "SELECT id, summary, action_text, action_for, due_text, risk_text, properties, entities,"
        " knowledge FROM classification_runs"
        " WHERE input_sha256 = %s AND model = %s AND policy_version = %s AND reused_from IS NULL"
        " ORDER BY id LIMIT 1",
        (item.sha256(), model, POLICY_VERSION),
    ).fetchone()
    if prior:
        labels = conn.execute(
            "SELECT label, probability FROM classification_labels WHERE run_id = %s",
            (prior["id"],),
        ).fetchall()
        return ClassificationResult(
            model,
            POLICY_VERSION,
            item.sha256(),
            {r["label"]: r["probability"] for r in labels},
            prior["summary"],
            prior["action_text"],
            tuple(prior["action_for"]),
            prior["due_text"],
            prior["risk_text"],
            tuple(prior["properties"]),
            tuple(prior["entities"]),
            Knowledge.from_json(prior["knowledge"]),
        ), int(prior["id"])
    return backends.classifier.classify(item, known), None


def _store_classification(
    conn: Connection,
    version_id: str,
    result: ClassificationResult,
    outcome: Outcome,
    reused_from: int | None,
) -> None:
    run_id = required(
        conn.execute(
            "INSERT INTO classification_runs (version_id, model, policy_version, input_sha256,"
            " disposition, reason_codes, summary, action_text, action_for, due_text, risk_text,"
            " reused_from, properties, entities, knowledge)"
            " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"
            " ON CONFLICT (version_id, model, policy_version) DO NOTHING RETURNING id",
            (
                version_id,
                result.model,
                result.policy_version,
                result.input_sha256,
                outcome.disposition.value,
                list(outcome.reason_codes),
                result.summary,
                result.action_text,
                list(result.action_for),
                result.due_text,
                result.risk_text,
                reused_from,
                list(result.properties),
                list(result.entities),
                json.dumps(result.knowledge.to_json()) if result.knowledge else None,
            ),
        ).fetchone()
    )["id"]
    decisions = result.decisions()
    with conn.cursor() as cur:
        cur.executemany(
            "INSERT INTO classification_labels (run_id, label, probability, decision)"
            " VALUES (%s, %s, %s, %s)",
            [
                (run_id, lb.name, result.probabilities.get(lb.name), decisions[lb.name].value)
                for lb in LABELS
            ],
        )


def _chunks(
    job: dict[str, Any], sender: str, body: str, attachments: list[dict[str, Any]]
) -> list[tuple[str, str | None, int, str, str]]:
    """(kind, source_ref, seq, display_text, embedding_input) for every chunk."""
    header = (
        f"Subject: {job['title'] or ''}\nFrom: {sender}\n"
        f"Date: {job['occurred_at']:%Y-%m-%d}\nMailbox: {job['mailbox_address']}\n"
    )
    out: list[tuple[str, str | None, int, str, str]] = []
    for seq, text in enumerate(chunk_text(body)):
        out.append(("email_body", None, seq, text, f"{header}\n{text}"))
    # One sequence across all attachments: chunks are unique per (version, kind, seq).
    seq = 0
    for a in attachments:
        for text in chunk_text(a["content"]):
            out.append(
                (
                    "attachment_text",
                    a["ref"],
                    seq,
                    text,
                    f"{header}Attachment: {a['name'] or ''}\n\n{text}",
                )
            )
            seq += 1
    return out


def _withdraw_prior(conn: Connection, job: dict[str, Any]) -> None:
    conn.execute(
        "UPDATE communication_versions SET processing_state = 'superseded'"
        " WHERE communication_id = %s AND processing_state = 'published' AND id <> %s",
        (job["communication_id"], job["version_id"]),
    )


def _redact(conn: Connection, job: dict[str, Any], redactor: Redactor) -> None:
    """Mask the subject, body and attachment text in place, before anything is
    classified, embedded or shown. The unmasked text is not kept (originals of
    attachment files in Blob Storage are, admin-only)."""
    rows = conn.execute(
        "SELECT text_kind, ref, content FROM version_texts WHERE version_id = %s"
        " ORDER BY text_kind DESC, ref",
        (job["version_id"],),
    ).fetchall()
    title = job["title"] or ""
    result = redactor.redact([clean_text(title), *(clean_text(r["content"]) for r in rows)])
    masked_title, *masked = result.texts
    for row, text in zip(rows, masked, strict=True):
        if text != row["content"]:
            conn.execute(
                "UPDATE version_texts SET content = %s, sha256 = %s"
                " WHERE version_id = %s AND text_kind = %s AND ref = %s",
                (text, _sha(text), job["version_id"], row["text_kind"], row["ref"]),
            )
    if masked_title != title:
        conn.execute(
            "UPDATE communications SET title = %s WHERE id = %s",
            (masked_title, job["communication_id"]),
        )
        job["title"] = masked_title
    conn.execute(
        "INSERT INTO policy_decisions (version_id, check_name, decision, reason_code,"
        " policy_version, service_ref) VALUES (%s, 'redaction', 'allow', %s, %s, %s)",
        (job["version_id"], result.reason_code(), POLICY_VERSION, type(redactor).__name__),
    )


def _learned(conn: Connection, backends: Backends) -> tuple[LearnedName, ...]:
    """Learned names for the classifier; none (and a warning) if they cannot be read."""
    try:
        with conn.transaction():
            return backends.learned.get(conn)
    except psycopg.Error as exc:  # e.g. before migration 0016
        log.warning("learned names not read: %s", type(exc).__name__)
        return ()


def _record_knowledge(
    conn: Connection, job: dict[str, Any], result: ClassificationResult, item: ClassificationInput
) -> None:
    """Add what the email says to the knowledge base. A failure here is logged and the
    message is still published: knowledge is an addition, never a gate."""
    if not knowledge_store.contributes(result):
        return
    knowledge = knowledge_store.knowledge_of(result)
    if knowledge.empty:
        return
    try:
        with conn.transaction():
            knowledge_store.record(
                conn,
                job["version_id"],
                knowledge,
                learned=item.learned,
                known=known_names(conn),
            )
    except psycopg.Error as exc:
        log.warning(
            "knowledge not recorded for version %s: %s", job["version_id"], type(exc).__name__
        )


def _profile_version(profile: PersonProfile) -> str:
    """Routing version plus a hash of the profile: editing a profile re-asks the model."""
    digest = _sha(
        json.dumps([profile.display_name, profile.addresses, profile.role, profile.not_to_confuse])
    )[:12]
    return f"{ROUTING_VERSION}:{digest}"


def _route_people(
    conn: Connection,
    job: dict[str, Any],
    router: PersonRouter,
    result: ClassificationResult,
    item: ClassificationInput,
) -> None:
    """Step 2: one decision per enabled person (rules first, then the model)."""
    for p in conn.execute(
        "SELECT key, display_name, addresses, role, not_to_confuse FROM action_people"
        " WHERE enabled ORDER BY key"
    ).fetchall():
        profile = PersonProfile(
            p["key"], p["display_name"], tuple(p["addresses"]), p["role"], p["not_to_confuse"]
        )
        version = _profile_version(profile)
        ruled_out = rule_out(result, item, profile, job["mailbox_address"])
        values: tuple[float | None, str, str | None, str | None, str]
        if ruled_out:
            values = (None, "no", None, ruled_out, "rules")
        else:
            prior = conn.execute(
                "SELECT probability, decision, action_text, reason_code, model FROM action_routes"
                " WHERE input_sha256 = %s AND person_key = %s AND policy_version = %s"
                " AND model <> 'rules' LIMIT 1",
                (item.sha256(), profile.key, version),
            ).fetchone()
            if prior:
                values = (
                    prior["probability"],
                    prior["decision"],
                    prior["action_text"],
                    prior["reason_code"],
                    prior["model"],
                )
            else:
                route = router.route(item, profile)
                values = (
                    route.probability,
                    route.decision.value,
                    route.action,
                    route.reason,
                    route.model,
                )
        conn.execute(
            "INSERT INTO action_routes (version_id, person_key, input_sha256, probability,"
            " decision, action_text, reason_code, model, policy_version)"
            " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)"
            " ON CONFLICT (version_id, person_key) DO UPDATE SET"
            " input_sha256 = EXCLUDED.input_sha256, probability = EXCLUDED.probability,"
            " decision = EXCLUDED.decision, action_text = EXCLUDED.action_text,"
            " reason_code = EXCLUDED.reason_code, model = EXCLUDED.model,"
            " policy_version = EXCLUDED.policy_version, created_at = now()",
            (
                job["version_id"],
                profile.key,
                item.sha256(),
                *values[:3],
                values[3],
                values[4],
                version,
            ),
        )


def _screen_text(
    job: dict[str, Any], body: str, attachments: list[dict[str, Any]], backends: Backends
) -> str:
    """With masking on (or switched off), the screener runs only Prompt Shields, so it
    gets only the text the classifier reads (subject, body and attachment caps
    below); masking still covers all indexed text. Under SENSITIVE_DATA_POLICY=
    restrict, the PII check must see everything that would be indexed."""
    if backends.redactor is None and not backends.masking_disabled:
        return "\n\n".join([job["title"] or "", body, *(a["content"] for a in attachments)])
    return "\n\n".join(
        [
            job["title"] or "",
            body[:CLASSIFY_BODY_CHARS],
            *(
                a["content"][:CLASSIFY_ATTACHMENT_CHARS]
                for a in attachments[:CLASSIFY_MAX_ATTACHMENTS]
            ),
        ]
    )


def _has_mail_rules(conn: Connection) -> bool:
    """False on a database without migration 0030."""
    row = conn.execute("SELECT to_regclass('ci.mail_rules') IS NOT NULL AS on_").fetchone()
    return bool(row and row["on_"])


def _quiet_by_rule(conn: Connection, version_id: str) -> None:
    """Applies the operators' "quiet" rules to this message before it is published:
    a matching email keeps its text and labels except risk and action, which
    become "no" (migration 0030)."""
    if _has_mail_rules(conn):
        conn.execute("SELECT * FROM apply_mail_rules(%s::uuid)", (version_id,)).fetchall()


def _prefilter(
    conn: Connection, job: dict[str, Any], backends: Backends, sender: str, body: str
) -> Outcome | None:
    """Skip obvious bulk and automated mail with no paid call (ci_processing.prefilter),
    unless an operator asked for this message to be processed in full."""
    if conn.execute(
        "SELECT 1 FROM policy_decisions WHERE version_id = %s AND check_name = 'prefilter'"
        " AND reason_code = 'operator_override'",
        (job["version_id"],),
    ).fetchone():
        return None
    has_real_attachment = any(
        not is_signature_image(a["name"], a["content_type"], a["size_bytes"], a["is_inline"])
        for a in conn.execute(
            "SELECT name, content_type, size_bytes, is_inline FROM email_attachments"
            " WHERE version_id = %s",
            (job["version_id"],),
        ).fetchall()
    )
    reason = bulk_skip_reason(
        sender=sender,
        subject=job["title"] or "",
        body=body,
        has_real_attachment=has_real_attachment,
        allowed_domains=backends.prefilter_allow_domains,
    )
    if reason is None and _has_mail_rules(conn):
        # An operator's "skip" rule for this subject (migration 0030).
        rule = conn.execute(
            "SELECT mail_rule_for(%s, %s, 'skip') AS id", (job["title"], sender)
        ).fetchone()
        reason = OPERATOR_RULE if rule and rule["id"] is not None else None
    if reason is None:
        return None
    conn.execute(
        "INSERT INTO policy_decisions (version_id, check_name, decision, reason_code,"
        " policy_version, service_ref) VALUES (%s, 'prefilter', 'reject', %s, %s, 'rules')",
        (job["version_id"], reason, PREFILTER_VERSION),
    )
    return Outcome(Disposition.NOT_INDEXED, (reason,))


def _not_published(conn: Connection, job: dict[str, Any], outcome: Outcome) -> Disposition:
    state = "held" if outcome.disposition is Disposition.HELD else "rejected"
    reason = f"{outcome.disposition.value}:{','.join(outcome.reason_codes)}"
    _withdraw_prior(conn, job)
    conn.execute(
        "UPDATE communication_versions SET processing_state = %s, hold_reason_code = %s"
        " WHERE id = %s",
        (state, reason, job["version_id"]),
    )
    conn.execute(
        "UPDATE communications SET active_version_id = NULL WHERE id = %s",
        (job["communication_id"],),
    )
    return outcome.disposition


def process_version(conn: Connection, job: dict[str, Any], backends: Backends) -> Disposition:
    if backends.extraction_enabled and backends.graph is not None:
        _extract_attachments(conn, job, backends)
    body, attachments = _texts(conn, job["version_id"])
    people = _participants(conn, job["communication_id"])
    sender = (people.get("from") or [""])[0]
    if backends.prefilter:
        skipped = _prefilter(conn, job, backends, sender, body)
        if skipped is not None:
            return _not_published(conn, job, skipped)
    screening = backends.screener.screen(_screen_text(job, body, attachments, backends))
    for check in screening.checks:
        conn.execute(
            "INSERT INTO policy_decisions (version_id, check_name, decision, reason_code,"
            " policy_version, service_ref) VALUES (%s, %s, %s, %s, %s, %s)",
            (
                job["version_id"],
                check.check_name,
                check.decision.value,
                check.reason_code,
                POLICY_VERSION,
                check.service_ref,
            ),
        )
    outcome = screening_gate(screening)
    if outcome is None and backends.masking_disabled:
        conn.execute(
            "INSERT INTO policy_decisions (version_id, check_name, decision, reason_code,"
            " policy_version, service_ref) VALUES (%s, 'redaction', 'allow', NULL, %s, %s)",
            (job["version_id"], POLICY_VERSION, DISABLED),
        )
    if outcome is None and backends.redactor is not None:
        try:
            _redact(conn, job, backends.redactor)
        except RedactionUnavailable as exc:
            log.warning("masking unavailable: %s", exc)
            outcome = Outcome(Disposition.HELD, ("redaction_pending",))
        else:
            body, attachments = _texts(conn, job["version_id"])
    result: ClassificationResult | None = None
    item: ClassificationInput | None = None
    if outcome is None:
        item = ClassificationInput(
            subject=job["title"] or "",
            body_text=body[:CLASSIFY_BODY_CHARS],
            sender=sender,
            to=tuple(people.get("to", [])),
            cc=tuple(people.get("cc", [])),
            sent=job["occurred_at"].isoformat(),
            attachments=tuple(
                (a["name"] or "", a["content"][:CLASSIFY_ATTACHMENT_CHARS])
                for a in attachments[:CLASSIFY_MAX_ATTACHMENTS]
            ),
            learned=_learned(conn, backends),
            reviewed=pick_examples(
                backends.reviews.get(conn) if backends.review_examples else [],
                backends.review_examples,
                sender=sender,
                exclude=str(job["communication_id"]),
            ),
        )
        result, reused_from = _classify(conn, backends, item)
        outcome = classification_outcome(result, mask_sensitive=backends.redactor is not None)
        _store_classification(conn, job["version_id"], result, outcome, reused_from)

    if not outcome.disposition.embedded:
        return _not_published(conn, job, outcome)

    if backends.router is not None and result is not None and item is not None:
        _route_people(conn, job, backends.router, result, item)
    if result is not None and item is not None:
        _record_knowledge(conn, job, result, item)
    _quiet_by_rule(conn, job["version_id"])

    pieces = _chunks(job, sender, body, attachments)
    # Keep generated text separate so a hit cannot be mistaken for quoted mail.
    if result and result.summary and pieces:
        for i, summary in enumerate(chunk_text(result.summary)):
            pieces.append(("provider_summary", "ai_summary", i, summary, summary))
    vectors = backends.embedder.embed([p[4] for p in pieces]) if pieces else []
    with conn.cursor() as cur:
        cur.executemany(
            "INSERT INTO chunks (version_id, communication_id, chunk_kind, seq, display_text,"
            " embedding_input_sha256, embedding_model, embedding, source_ref)"
            " VALUES (%s, %s, %s, %s, %s, %s, %s, %s::vector, %s)",
            [
                (
                    job["version_id"],
                    job["communication_id"],
                    kind,
                    seq,
                    clean_text(text),
                    _sha(emb_input),
                    backends.embedder.model,
                    str(vector),
                    ref,
                )
                for (kind, ref, seq, text, emb_input), vector in zip(pieces, vectors, strict=True)
            ],
        )
    if conn.execute("SELECT ci.active_dataset() IS NULL AS paused").fetchone() == {"paused": True}:
        raise RuntimeError("mode_paused_before_publish")
    _withdraw_prior(conn, job)
    conn.execute(
        "UPDATE communication_versions SET processing_state = 'published', published_at = now()"
        " WHERE id = %s",
        (job["version_id"],),
    )
    conn.execute(
        "UPDATE communications SET active_version_id = %s WHERE id = %s",
        (job["version_id"], job["communication_id"]),
    )
    return outcome.disposition


def process_one(conn: Connection, backends: Backends) -> str | None:
    """Claim and process one version; returns its outcome, or None when nothing is queued."""
    job = _claim(conn)
    if job is None:
        conn.rollback()
        return None
    try:
        # A savepoint: on failure the work is undone but the row lock is kept,
        # so no other worker can claim the version before it is marked failed.
        with conn.transaction():
            disposition = process_version(conn, job, backends)
        conn.commit()
        return disposition.value
    except Exception as exc:  # recorded as a content-free code, then the run continues
        code = type(exc).__name__[:60]
        if isinstance(exc, AzureServiceError):  # its message is service, status and code only
            code = f"{code}: {exc}"[:120]
        log.warning("processing failed for version %s: %s", job["version_id"], code)
        conn.execute(
            "UPDATE communication_versions SET processing_state = 'failed', last_error_code = %s"
            " WHERE id = %s",
            (code, job["version_id"]),
        )
        conn.commit()
        return "failed"


def process_all(
    connect: Callable[[], Connection],
    backends: Backends,
    *,
    limit: int | None = None,
    workers: int = 4,
    max_seconds: float | None = None,
    progress: Callable[[dict[str, int]], None] | None = None,
    progress_seconds: float = 60.0,
) -> Counter[str]:
    """Process until nothing is queued, ``limit`` versions are done, or ``max_seconds``
    pass (checked before each claim, so a run can overrun by one message).

    ``progress`` receives the counts so far about every ``progress_seconds`` (from
    one worker at a time); a failing callback is logged and never stops the run."""
    counts: Counter[str] = Counter()
    budget = [limit if limit is not None else 10**12]
    lock = threading.Lock()
    deadline = time.monotonic() + max_seconds if max_seconds is not None else None
    running: Counter[str] = Counter()
    last_report = [time.monotonic()]

    def report(outcome: str) -> None:
        with lock:
            running[outcome] += 1
            due = progress is not None and time.monotonic() - last_report[0] >= progress_seconds
            if due:
                last_report[0] = time.monotonic()
                snapshot = dict(running)
        if due and progress is not None:
            try:
                progress(snapshot)
            except Exception as exc:  # progress is informational only
                log.warning("progress not recorded: %s", type(exc).__name__)

    def take() -> bool:
        if deadline is not None and time.monotonic() >= deadline:
            return False
        with lock:
            budget[0] -= 1
            return budget[0] >= 0

    def worker() -> Counter[str]:
        local: Counter[str] = Counter()
        with connect() as conn:
            while take():
                outcome = process_one(conn, backends)
                if outcome is None:
                    break
                local[outcome] += 1
                report(outcome)
        return local

    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        for result in pool.map(lambda _: worker(), range(max(1, workers))):
            counts.update(result)
    return counts


def _requeue(conn: Connection, versions: list[Any]) -> int:
    """Remove a version's derived data (chunks, classification, screening records)
    and put it back to ``fetched`` for the process timer. Until it is reprocessed
    the message is not searchable (minutes). The caller commits."""
    if not versions:
        return 0
    conn.execute(
        "UPDATE classification_runs SET reused_from = NULL WHERE reused_from IN"
        " (SELECT id FROM classification_runs WHERE version_id = ANY(%s))",
        (versions,),
    )
    for table in (
        "chunks",
        "classification_runs",
        "policy_decisions",
        "action_routes",
        "kg_mentions",
        "kg_relations",
    ):
        conn.execute(f"DELETE FROM {table} WHERE version_id = ANY(%s)", (versions,))  # noqa: S608
    if required(conn.execute("SELECT to_regclass('ci.risk_ratings') IS NOT NULL AS ok").fetchone())[
        "ok"
    ]:
        conn.execute("DELETE FROM risk_ratings WHERE version_id = ANY(%s)", (versions,))
    conn.execute(
        "UPDATE communication_versions SET processing_state = 'fetched', hold_reason_code = NULL,"
        " last_error_code = NULL WHERE id = ANY(%s)",
        (versions,),
    )
    return len(versions)


def requeue_unextracted_attachments(conn: Connection, limit: int | None = None) -> int:
    """Reprocess published messages whose real (non-inline) attachments were never
    read, e.g. processed by a worker running with attachment extraction off (a
    backfill helper without Graph access). The reprocessing worker must have
    extraction on. Each message is classified again, since its input changes.
    Returns the number of messages requeued."""
    versions = [
        r["version_id"]
        for r in conn.execute(
            "SELECT DISTINCT a.version_id FROM email_attachments a"
            " JOIN communication_versions v ON v.id = a.version_id"
            " WHERE a.extraction_status = 'not_attempted' AND NOT a.is_inline"
            " AND v.processing_state = 'published'"
            " LIMIT %s",
            (limit if limit else 10**9,),
        ).fetchall()
    ]
    return _requeue(conn, versions)


def requeue_failed_attachments(conn: Connection) -> int:
    """Reprocess every message with an attachment whose extraction failed or timed out,
    reading those attachments again. Returns the number of messages requeued."""
    versions = [
        r["version_id"]
        for r in conn.execute(
            "SELECT DISTINCT a.version_id FROM email_attachments a"
            " JOIN communication_versions v ON v.id = a.version_id"
            " WHERE a.extraction_status IN ('failed', 'timeout')"
            " AND v.processing_state IN ('published', 'held', 'rejected')"
        ).fetchall()
    ]
    if not versions:
        return 0
    conn.execute(
        "DELETE FROM version_texts WHERE version_id = ANY(%s) AND text_kind = 'attachment'"
        " AND ref IN (SELECT native_attachment_id FROM email_attachments"
        "  WHERE version_id = ANY(%s) AND extraction_status IN ('failed', 'timeout'))",
        (versions, versions),
    )
    conn.execute(
        "UPDATE email_attachments SET extraction_status = 'not_attempted', extractor = NULL,"
        " extracted_chars = NULL WHERE version_id = ANY(%s)"
        " AND extraction_status IN ('failed', 'timeout')",
        (versions,),
    )
    return _requeue(conn, versions)


def requeue_zips_and_large_attachments(conn: Connection, max_bytes: int) -> int:
    """Reprocess messages with a ZIP archive that an older extractor could not read, or an
    attachment that was over the size limit then and fits ``max_bytes`` now (Matthew,
    2026-11-18: ZIPs read, limit 50 MB). Those attachments are downloaded and read again;
    each message is classified again, since its input changes. Returns the number of
    messages requeued."""
    match = (
        "((a.extraction_status = 'unsupported' AND a.extractor IS DISTINCT FROM %(extractor)s"
        "   AND (lower(a.name) LIKE '%%.zip'"
        "    OR lower(coalesce(a.content_type, '')) LIKE '%%zip%%'))"
        " OR (a.extraction_status = 'too_large' AND a.size_bytes <= %(max_bytes)s))"
    )
    params = {"extractor": EXTRACTOR_VERSION, "max_bytes": max_bytes}
    versions = [
        r["version_id"]
        for r in conn.execute(
            "SELECT DISTINCT a.version_id FROM email_attachments a"  # noqa: S608 - constant
            " JOIN communication_versions v ON v.id = a.version_id"
            f" WHERE {match}"
            " AND v.processing_state IN ('published', 'held', 'rejected')",
            params,
        ).fetchall()
    ]
    if not versions:
        return 0
    conn.execute(
        "UPDATE email_attachments a SET extraction_status = 'not_attempted', extractor = NULL,"  # noqa: S608
        f" extracted_chars = NULL WHERE a.version_id = ANY(%(versions)s) AND {match}",
        {**params, "versions": versions},
    )
    return _requeue(conn, versions)


def requeue_for_remask(conn: Connection) -> int:
    """Reprocess every processed message so the current masking rules apply to text
    that was stored or indexed before them. Extracted attachment text is kept (and
    masked when reprocessed). Returns the number of messages requeued."""
    versions = [
        r["id"]
        for r in conn.execute(
            "SELECT id FROM communication_versions"
            " WHERE processing_state IN ('published', 'rejected', 'held', 'failed')"
        ).fetchall()
    ]
    return _requeue(conn, versions)


def requeue_skipped(conn: Connection, domain: str | None = None) -> int:
    """Reprocess mail the pre-filter skipped (all of it, or one sender domain) in full:
    each requeued message carries an override, so the pre-filter lets it through."""
    domain = (domain or "").strip().lower().lstrip("@") or None
    versions = [
        r["id"]
        for r in conn.execute(
            "SELECT v.id FROM communication_versions v"
            " WHERE v.processing_state = 'rejected' AND EXISTS (SELECT 1 FROM policy_decisions d"
            "  WHERE d.version_id = v.id AND d.check_name = 'prefilter' AND d.decision = 'reject')"
            " AND (%(domain)s::text IS NULL OR EXISTS (SELECT 1 FROM communication_participants cp"
            "  JOIN participants p ON p.id = cp.participant_id"
            "  WHERE cp.communication_id = v.communication_id AND cp.role = 'from'"
            "  AND (p.email_normalized LIKE '%%@' || %(domain)s"
            "   OR p.email_normalized LIKE '%%.' || %(domain)s)))",
            {"domain": domain},
        ).fetchall()
    ]
    _requeue(conn, versions)
    with conn.cursor() as cur:
        cur.executemany(
            "INSERT INTO policy_decisions (version_id, check_name, decision, reason_code,"
            " policy_version, service_ref) VALUES (%s, 'prefilter', 'allow',"
            " 'operator_override', %s, 'operator')",
            [(v, PREFILTER_VERSION) for v in versions],
        )
    return len(versions)


def record_usage(
    conn: Connection, rows: list[UsageRow], *, source: str, run_id: int | None = None
) -> None:
    """Store drained meter totals (counts only) for the cost page."""
    with conn.cursor() as cur:
        cur.executemany(
            "INSERT INTO ai_usage (run_id, source, meter, model, calls, input_tokens,"
            " output_tokens, characters, records) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
            [
                (
                    run_id,
                    source,
                    r.meter,
                    r.model,
                    r.calls,
                    r.input_tokens,
                    r.output_tokens,
                    r.characters,
                    r.records,
                )
                for r in rows
                if r.calls
            ],
        )


def requeue_unscreened(conn: Connection) -> int:
    """Reprocess every message handled while Prompt Shields or masking was switched
    off, so the checks run on it now (the paid steps run again)."""
    versions = [
        r["id"]
        for r in conn.execute(
            "SELECT v.id FROM communication_versions v"
            " WHERE v.processing_state IN ('published', 'rejected', 'held', 'failed')"
            " AND EXISTS (SELECT 1 FROM policy_decisions d WHERE d.version_id = v.id"
            "  AND d.service_ref = %s)",
            (DISABLED,),
        ).fetchall()
    ]
    return _requeue(conn, versions)


def retry_failed(conn: Connection) -> int:
    rows = conn.execute(
        "UPDATE communication_versions SET processing_state = 'fetched', last_error_code = NULL"
        " WHERE processing_state = 'failed' RETURNING id"
    ).fetchall()
    return len(rows)
