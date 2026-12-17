"""Operator actions: mode changes, mailbox approvals and exclusions.

Each action writes an ``audit_events`` row in the same transaction. Functions
do not commit; the caller owns the transaction. Audit details hold ids, states
and reason codes only.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal

from ci_core.db import Connection, required
from ci_core.runtime import Mode, RuntimeConfig, active_config

Dataset = Literal["test", "production"]
_ADDRESS = re.compile(r"^[^@\s]+@[a-z0-9.-]+\.[a-z]{2,}$")
_DOMAIN = re.compile(r"^[a-z0-9.-]+\.[a-z]{2,}$")
_REASON = re.compile(r"^[a-z0-9_]{3,64}$")


class OperatorError(ValueError):
    pass


@dataclass(frozen=True)
class MailboxRow:
    scope_id: str
    address: str
    recipient_type: str
    scope_state: str
    test_approved: bool
    production_approved: bool
    excluded: bool


def audit(
    conn: Connection,
    actor: str,
    action: str,
    target_type: str | None = None,
    target_id: str | None = None,
    details: dict[str, Any] | None = None,
    *,
    actor_type: Literal["operator", "service", "user"] = "operator",
) -> None:
    conn.execute(
        "INSERT INTO audit_events (actor_type, actor_id, action, target_type, target_id, details)"
        " VALUES (%s, %s, %s, %s, %s, %s)",
        (actor_type, actor, action, target_type, target_id, json.dumps(details or {})),
    )


def set_mode(conn: Connection, mode: Mode, actor: str, note: str | None = None) -> RuntimeConfig:
    """Activate a new revision. Does not approve scopes or enable sources (ADR-004)."""
    if mode not in ("test", "production", "paused"):
        raise OperatorError(f"unknown mode {mode!r}")
    previous = conn.execute(
        "SELECT revision, mode, enabled_providers FROM runtime_config WHERE is_active FOR UPDATE"
    ).fetchone()
    providers = list(previous["enabled_providers"]) if previous else ["email"]
    conn.execute("UPDATE runtime_config SET is_active = false WHERE is_active")
    row = required(
        conn.execute(
            "INSERT INTO runtime_config (mode, enabled_providers, is_active, activated_at,"
            " activated_by, notes) VALUES (%s, %s, true, now(), %s, %s) RETURNING revision",
            (mode, providers, actor, note),
        ).fetchone()
    )
    audit(
        conn,
        actor,
        "mode_change",
        "runtime_config",
        str(row["revision"]),
        {"from": previous["mode"] if previous else None, "to": mode},
    )
    return active_config(conn)


def list_mailboxes(conn: Connection) -> list[MailboxRow]:
    rows = conn.execute(
        """
        SELECT s.id::text AS scope_id, m.primary_smtp_address AS address, m.recipient_type,
               s.scope_state, s.test_approved, s.production_approved,
               EXISTS (SELECT 1 FROM exclusions e
                       WHERE e.exclusion_kind = 'scope' AND e.revoked_at IS NULL
                         AND e.scope_kind = s.scope_kind
                         AND e.native_scope_id = s.native_scope_id) AS excluded
        FROM source_scopes s JOIN email_mailboxes m ON m.scope_id = s.id
        ORDER BY m.primary_smtp_address
        """
    ).fetchall()
    return [MailboxRow(**row) for row in rows]


def list_participant_exclusions(conn: Connection) -> list[dict[str, Any]]:
    return conn.execute(
        "SELECT id::text, exclusion_kind, pattern, reason_code, created_by, created_at"
        " FROM exclusions WHERE exclusion_kind IN ('participant_address', 'participant_domain')"
        " AND revoked_at IS NULL ORDER BY pattern"
    ).fetchall()


def _mailbox(conn: Connection, address: str) -> dict[str, Any]:
    row = conn.execute(
        "SELECT s.id::text AS scope_id, s.scope_kind, s.native_scope_id"
        " FROM source_scopes s JOIN email_mailboxes m ON m.scope_id = s.id"
        " WHERE m.primary_smtp_address = %s",
        (address.strip().lower(),),
    ).fetchone()
    if row is None:
        raise OperatorError(f"{address} is not in the mailbox inventory; run inventory sync first")
    return row


def _reason(reason: str) -> str:
    if not _REASON.match(reason):
        raise OperatorError("reason must be a code like 'personal_mailbox' (a-z, 0-9, _)")
    return reason


def approve_mailbox(
    conn: Connection, address: str, dataset: Dataset, actor: str, *, revoke: bool = False
) -> None:
    """Set or clear the dataset approval. An active exclusion still wins."""
    mailbox = _mailbox(conn, address)
    column = {"test": "test_approved", "production": "production_approved"}[dataset]
    conn.execute(
        f"UPDATE source_scopes SET {column} = %s, approved_by = %s, approved_at = now()"  # noqa: S608
        " WHERE id = %s",
        (not revoke, actor, mailbox["scope_id"]),
    )
    action = "scope_unapprove" if revoke else "scope_approve"
    audit(conn, actor, action, "source_scope", mailbox["scope_id"], {"dataset": dataset})


def exclude_mailbox(
    conn: Connection, address: str, actor: str, *, reason: str | None = None, revoke: bool = False
) -> None:
    mailbox = _mailbox(conn, address)
    if revoke:
        updated = conn.execute(
            "UPDATE exclusions SET revoked_at = now(), revoked_by = %s"
            " WHERE exclusion_kind = 'scope' AND revoked_at IS NULL"
            " AND scope_kind = %s AND native_scope_id = %s RETURNING id::text",
            (actor, mailbox["scope_kind"], mailbox["native_scope_id"]),
        ).fetchall()
        if not updated:
            raise OperatorError(f"{address} has no active exclusion")
        audit(
            conn,
            actor,
            "scope_unexclude",
            "source_scope",
            mailbox["scope_id"],
            {"exclusion_ids": [r["id"] for r in updated]},
        )
        return
    if reason is None:
        raise OperatorError("an exclusion needs --reason")
    row = conn.execute(
        "INSERT INTO exclusions (exclusion_kind, scope_kind, native_scope_id, reason_code,"
        " created_by) VALUES ('scope', %s, %s, %s, %s)"
        " ON CONFLICT DO NOTHING RETURNING id::text",
        (mailbox["scope_kind"], mailbox["native_scope_id"], _reason(reason), actor),
    ).fetchone()
    if row is None:
        raise OperatorError(f"{address} is already excluded")
    audit(
        conn,
        actor,
        "scope_exclude",
        "source_scope",
        mailbox["scope_id"],
        {"exclusion_id": row["id"], "reason_code": reason},
    )


def parse_participant(pattern: str) -> tuple[str, str]:
    """``someone@example.com`` -> address exclusion; ``@example.com`` -> domain exclusion."""
    value = pattern.strip().lower()
    if value.startswith("@") and _DOMAIN.match(value[1:]):
        return "participant_domain", value[1:]
    if _ADDRESS.match(value):
        return "participant_address", value
    raise OperatorError("use an address (name@example.com) or a domain (@example.com)")


def exclude_participant(
    conn: Connection, pattern: str, actor: str, *, reason: str | None = None, revoke: bool = False
) -> None:
    """Hide every occurrence with this participant, in every mailbox."""
    kind, value = parse_participant(pattern)
    if revoke:
        updated = conn.execute(
            "UPDATE exclusions SET revoked_at = now(), revoked_by = %s"
            " WHERE exclusion_kind = %s AND pattern = %s AND revoked_at IS NULL RETURNING id::text",
            (actor, kind, value),
        ).fetchall()
        if not updated:
            raise OperatorError(f"no active exclusion for {pattern}")
        audit(conn, actor, "participant_unexclude", "exclusion", updated[0]["id"])
        return
    if reason is None:
        raise OperatorError("an exclusion needs --reason")
    row = conn.execute(
        "INSERT INTO exclusions (exclusion_kind, pattern, reason_code, created_by)"
        " VALUES (%s, %s, %s, %s) ON CONFLICT DO NOTHING RETURNING id::text",
        (kind, value, _reason(reason), actor),
    ).fetchone()
    if row is None:
        raise OperatorError(f"{pattern} is already excluded")
    audit(conn, actor, "participant_exclude", "exclusion", row["id"], {"reason_code": reason})


READER_LIMIT_KINDS = ("mailbox", "person", "domain", "term")


def list_reader_limits(conn: Connection) -> list[dict[str, Any]]:
    """Active per-reader limits (migration 0024), by reader; none before it is applied."""
    found = conn.execute("SELECT to_regclass('ci.reader_restrictions') AS t").fetchone()
    if not found or not found["t"]:
        return []
    return conn.execute(
        "SELECT id::text, reader_address, kind, value, reason_code, created_by, created_at"
        " FROM reader_restrictions WHERE revoked_at IS NULL"
        " ORDER BY reader_address, kind, value"
    ).fetchall()


def _limit_value(kind: str, value: str) -> str:
    v = value.strip().lower()
    if kind in ("mailbox", "person"):
        if not _ADDRESS.match(v):
            raise OperatorError(f"a {kind} limit needs an email address")
    elif kind == "domain":
        v = v.removeprefix("@")
        if not _DOMAIN.match(v):
            raise OperatorError("a domain limit needs a domain like example.com")
    elif kind == "term":
        if not 3 <= len(v) <= 200:
            raise OperatorError("a term limit needs 3 to 200 characters")
    else:
        raise OperatorError(f"kind must be one of {', '.join(READER_LIMIT_KINDS)}")
    return v


def limit_reader(
    conn: Connection,
    reader: str,
    kind: str,
    value: str,
    actor: str,
    *,
    reason: str | None = None,
    revoke: bool = False,
) -> None:
    """Hide matching mail from one reader, except mail they are on (migration 0024)."""
    who = reader.strip().lower()
    if not _ADDRESS.match(who):
        raise OperatorError("the reader must be their sign-in email address")
    v = _limit_value(kind, value)
    if revoke:
        updated = conn.execute(
            "UPDATE reader_restrictions SET revoked_at = now(), revoked_by = %s"
            " WHERE reader_address = %s AND kind = %s AND value = %s AND revoked_at IS NULL"
            " RETURNING id::text",
            (actor, who, kind, v),
        ).fetchall()
        if not updated:
            raise OperatorError(f"no active {kind} limit {v} for {who}")
        audit(conn, actor, "reader_limit_remove", "reader_restriction", updated[0]["id"])
        return
    if reason is None:
        raise OperatorError("a limit needs a reason code")
    row = conn.execute(
        "INSERT INTO reader_restrictions (reader_address, kind, value, reason_code, created_by)"
        " VALUES (%s, %s, %s, %s, %s) ON CONFLICT DO NOTHING RETURNING id::text",
        (who, kind, v, _reason(reason), actor),
    ).fetchone()
    if row is None:
        raise OperatorError(f"{who} already has the {kind} limit {v}")
    audit(
        conn,
        actor,
        "reader_limit_add",
        "reader_restriction",
        row["id"],
        {"reader": who, "kind": kind, "reason_code": reason},
    )


# What a risk-only reader (Communications.Reader.Risks) is shown of each risk
# email (migration 0029); ci_retrieval.risk_access applies it.
RISK_FIELDS = (
    "date",
    "property",
    "category",
    "summary",
    "rating",
    "sender_domain",
    "subject",
    "sender",
    "documents",
)


def list_risk_fields(conn: Connection) -> list[dict[str, Any]]:
    """Each risk-only reader's chosen fields; none before migration 0029."""
    found = conn.execute("SELECT to_regclass('ci.reader_risk_fields') AS t").fetchone()
    if not found or not found["t"]:
        return []
    return conn.execute(
        "SELECT reader_address, fields, updated_by, updated_at FROM reader_risk_fields"
        " ORDER BY reader_address"
    ).fetchall()


def set_risk_fields(
    conn: Connection, reader: str, fields: list[str] | None, actor: str
) -> list[str] | None:
    """Sets which fields of each risk email one reader is shown; ``None`` removes
    the row (counts and charts only, the same as an empty list)."""
    who = reader.strip().lower()
    if not _ADDRESS.match(who):
        raise OperatorError("the reader must be their sign-in email address")
    if fields is None:
        conn.execute("DELETE FROM reader_risk_fields WHERE reader_address = %s", (who,))
        audit(conn, actor, "risk_fields_clear", "reader_risk_fields", None, {"reader": who})
        return None
    unknown = sorted(set(fields) - set(RISK_FIELDS))
    if unknown:
        raise OperatorError(f"unknown field {', '.join(unknown)}; use {', '.join(RISK_FIELDS)}")
    chosen = [f for f in RISK_FIELDS if f in fields]
    conn.execute(
        "INSERT INTO reader_risk_fields (reader_address, fields, updated_by) VALUES (%s, %s, %s)"
        " ON CONFLICT (reader_address) DO UPDATE SET fields = EXCLUDED.fields,"
        " updated_by = EXCLUDED.updated_by, updated_at = now()",
        (who, chosen, actor),
    )
    audit(
        conn,
        actor,
        "risk_fields_set",
        "reader_risk_fields",
        None,
        {"reader": who, "fields": chosen},
    )
    return chosen


MAIL_RULE_EFFECTS = ("quiet", "skip")


def list_mail_rules(conn: Connection) -> list[dict[str, Any]]:
    """Active mail rules (migration 0030) with how many stored emails each matches;
    none before the migration is applied."""
    found = conn.execute("SELECT to_regclass('ci.mail_rules') AS t").fetchone()
    if not found or not found["t"]:
        return []
    return conn.execute(
        "SELECT r.id::text, r.subject_contains, r.sender_address, r.effect, r.note,"
        " r.created_by, r.created_at, mail_rule_matches(r.id) AS matching_emails"
        " FROM mail_rules r WHERE r.revoked_at IS NULL ORDER BY r.id"
    ).fetchall()


def apply_mail_rules(conn: Connection) -> dict[str, int]:
    """Makes stored risk and action answers match the current quiet rules."""
    row = required(conn.execute("SELECT * FROM apply_mail_rules()").fetchone())
    return {
        "muted_emails": int(row["muted_emails"]),
        "restored_emails": int(row["restored_emails"]),
    }


def add_mail_rule(
    conn: Connection,
    subject_contains: str,
    effect: str,
    actor: str,
    *,
    sender: str | None = None,
    note: str | None = None,
) -> dict[str, int]:
    """Keeps emails whose subject contains these words out of risks and action
    items (``quiet``) or unprocessed (``skip``); replies and forwards never match."""
    words = " ".join(subject_contains.lower().split())
    if not 6 <= len(words) <= 200:
        raise OperatorError("the subject words need 6 to 200 characters, so a rule stays narrow")
    if effect not in MAIL_RULE_EFFECTS:
        raise OperatorError(f"effect must be one of {', '.join(MAIL_RULE_EFFECTS)}")
    who = (sender or "").strip().lower() or None
    if who and not _ADDRESS.match(who):
        raise OperatorError("the sender must be an email address")
    text = (note or "").strip()[:200] or None
    row = conn.execute(
        "INSERT INTO mail_rules (subject_contains, sender_address, effect, note, created_by)"
        " VALUES (%s, %s, %s, %s, %s) ON CONFLICT DO NOTHING RETURNING id::text",
        (words, who, effect, text, actor),
    ).fetchone()
    if row is None:
        raise OperatorError("that rule already exists")
    audit(
        conn,
        actor,
        "mail_rule_add",
        "mail_rule",
        row["id"],
        {"effect": effect, "sender": who, "subject_chars": len(words)},
    )
    return apply_mail_rules(conn)


def remove_mail_rule(conn: Connection, rule_id: str, actor: str) -> dict[str, int]:
    """Removes a rule; quieted emails get the AI's original answers back."""
    if not rule_id.isdigit():
        raise OperatorError("no such rule")
    row = conn.execute(
        "UPDATE mail_rules SET revoked_at = now(), revoked_by = %s"
        " WHERE id = %s AND revoked_at IS NULL RETURNING id::text",
        (actor, int(rule_id)),
    ).fetchone()
    if row is None:
        raise OperatorError("no such rule")
    audit(conn, actor, "mail_rule_remove", "mail_rule", row["id"])
    return apply_mail_rules(conn)


def revoke_direct_grant(conn: Connection, grant_id: str, actor: str) -> None:
    """End one person's direct reading grant (an ``access_grants`` row for a user,
    made with ``ci grant add``). Grants to app roles are not ended here."""
    row = conn.execute(
        "UPDATE access_grants SET revoked_at = now() WHERE id::text = %s"
        " AND principal_type = 'entra_user' AND revoked_at IS NULL"
        " RETURNING corpus_id::text AS corpus, principal_id",
        (grant_id,),
    ).fetchone()
    if row is None:
        raise OperatorError("no such direct grant (it may already be removed)")
    audit(conn, actor, "grant_revoke", "corpus", row["corpus"], {"principal": row["principal_id"]})


def approve_all_enrolled(conn: Connection, dataset: Dataset, actor: str) -> int:
    """Approve every reachable (``enrolled``) mailbox not yet approved; exclusions still win."""
    column = {"test": "test_approved", "production": "production_approved"}[dataset]
    rows = conn.execute(
        "SELECT m.primary_smtp_address AS address FROM source_scopes s"  # noqa: S608
        f" JOIN email_mailboxes m ON m.scope_id = s.id WHERE s.scope_state = 'enrolled'"
        f" AND NOT s.{column} ORDER BY 1"
    ).fetchall()
    for r in rows:
        approve_mailbox(conn, r["address"], dataset, actor)
    return len(rows)


_KEY = re.compile(r"^[a-z0-9_]{2,40}$")


def list_people(conn: Connection) -> list[dict[str, Any]]:
    """Profiles for step 2 of action items (ci_processing.routing)."""
    return conn.execute(
        "SELECT key, display_name, addresses, role, not_to_confuse, enabled, updated_by,"
        " updated_at FROM action_people ORDER BY key"
    ).fetchall()


def set_person(
    conn: Connection,
    actor: str,
    key: str,
    *,
    display_name: str,
    addresses: list[str],
    role: str = "",
    not_to_confuse: str = "",
    enabled: bool = True,
) -> None:
    """Create or replace a profile. Changing it makes processing re-ask the model."""
    if not _KEY.match(key):
        raise OperatorError("key must look like chuck_sr (a-z, 0-9, _)")
    cleaned = sorted({a.strip().lower() for a in addresses if a.strip()})
    if not cleaned or not all(_ADDRESS.match(a) for a in cleaned):
        raise OperatorError("give at least one valid email address")
    if not display_name.strip():
        raise OperatorError("give the person's name as people write it, e.g. Chuck Sr.")
    for text, limit in ((role, 500), (not_to_confuse, 1000)):
        if len(text) > limit:
            raise OperatorError(f"keep role and 'not to confuse with' under {limit} characters")
    conn.execute(
        "INSERT INTO action_people (key, display_name, addresses, role, not_to_confuse,"
        " enabled, updated_by) VALUES (%s, %s, %s, %s, %s, %s, %s)"
        " ON CONFLICT (key) DO UPDATE SET display_name = EXCLUDED.display_name,"
        " addresses = EXCLUDED.addresses, role = EXCLUDED.role,"
        " not_to_confuse = EXCLUDED.not_to_confuse, enabled = EXCLUDED.enabled,"
        " updated_by = EXCLUDED.updated_by, updated_at = now()",
        (key, display_name.strip(), cleaned, role.strip(), not_to_confuse.strip(), enabled, actor),
    )
    audit(
        conn,
        actor,
        "person_profile_set",
        "action_people",
        key,
        {"addresses": len(cleaned), "enabled": enabled},
    )


NAME_KINDS = ("property", "entity")


def list_names(conn: Connection) -> list[dict[str, Any]]:
    """Canonical property/project and legal-entity names (shown to the classifier)."""
    return conn.execute(
        "SELECT kind, canonical, aliases, created_by, created_at FROM known_names"
        " ORDER BY kind, lower(canonical)"
    ).fetchall()


def add_name(
    conn: Connection, actor: str, kind: str, canonical: str, aliases: list[str] | None = None
) -> None:
    """Add a canonical name, or replace the aliases of an existing one (same kind and name)."""
    if kind not in NAME_KINDS:
        raise OperatorError("kind must be property or entity")
    name = " ".join(canonical.split())
    if not 0 < len(name) <= 120:
        raise OperatorError("give a name of 1 to 120 characters")
    cleaned = sorted(
        {" ".join(a.split()) for a in aliases or [] if a.strip()} - {name}, key=str.casefold
    )
    if any(len(a) > 120 for a in cleaned):
        raise OperatorError("keep each alias under 120 characters")
    conn.execute(
        "INSERT INTO known_names (kind, canonical, aliases, created_by) VALUES (%s, %s, %s, %s)"
        " ON CONFLICT (kind, lower(canonical)) DO UPDATE SET aliases = EXCLUDED.aliases",
        (kind, name, cleaned, actor),
    )
    audit(
        conn, actor, "known_name_set", "known_names", None, {"kind": kind, "aliases": len(cleaned)}
    )


def remove_name(conn: Connection, actor: str, kind: str, canonical: str) -> None:
    removed = conn.execute(
        "DELETE FROM known_names WHERE kind = %s AND lower(canonical) = lower(%s) RETURNING id",
        (kind, " ".join(canonical.split())),
    ).fetchall()
    if not removed:
        raise OperatorError(f"no {kind} named {canonical!r}")
    audit(conn, actor, "known_name_removed", "known_names", str(removed[0]["id"]), {"kind": kind})


# ----- knowledge base corrections (migration 0016) ---------------------------
# The base is built without approval; these let an operator correct it. They
# change how entries are shown and counted, never the stored mentions, so each
# one can be undone.


def _entity(conn: Connection, entity_id: int) -> dict[str, Any]:
    row = conn.execute(
        "SELECT id, kind, name, name_override, merged_into, hidden,"
        " to_jsonb(e) ->> 'detail_override' AS detail_override"  # NULL before migration 0020
        " FROM kg_entities e WHERE id = %s",
        (entity_id,),
    ).fetchone()
    if row is None:
        raise OperatorError(f"no knowledge entry {entity_id}")
    return dict(row)


def knowledge_entry(conn: Connection, entity_id: int) -> dict[str, Any]:
    """An entry's correction state and the entries merged into it (operators only)."""
    entry = _entity(conn, entity_id)
    entry["merged_from"] = conn.execute(
        "SELECT id, name FROM kg_entities WHERE merged_into = %s ORDER BY id", (entity_id,)
    ).fetchall()
    return entry


def hidden_knowledge(conn: Connection) -> list[dict[str, Any]]:
    return conn.execute(
        "SELECT id, kind, coalesce(name_override, name) AS name, updated_by, updated_at"
        " FROM kg_entities WHERE hidden ORDER BY updated_at DESC NULLS LAST, id"
    ).fetchall()


def _touch(
    conn: Connection, actor: str, entity_ids: list[int], changes: str, values: tuple[Any, ...]
) -> None:
    conn.execute(
        f"UPDATE kg_entities SET {changes}, updated_by = %s, updated_at = now()"  # noqa: S608
        " WHERE id = ANY(%s)",
        (*values, actor, entity_ids),
    )


def merge_knowledge(conn: Connection, actor: str, source_id: int, target_id: int) -> None:
    """Count ``source`` (and anything already merged into it) as ``target`` from now on;
    a target that is itself merged is followed to its root.

    Kinds may differ (a person the AI took for a project merges into that person,
    and is shown as one), but a person never merges into another kind: people
    are keyed by address, and participant exclusions are checked on the entry
    readers see."""
    source, target = _entity(conn, source_id), _entity(conn, target_id)
    if target["merged_into"] is not None:
        target = _entity(conn, target["merged_into"])
    if source["kind"] == "person" and target["kind"] != "person":
        raise OperatorError("a person can only be merged into another person")
    if source["id"] == target["id"] or source["merged_into"] == target["id"]:
        raise OperatorError("those entries are already one")
    moved = [
        r["id"]
        for r in conn.execute(
            "SELECT id FROM kg_entities WHERE id = %s OR merged_into = %s", (source["id"],) * 2
        ).fetchall()
    ]
    _touch(conn, actor, moved, "merged_into = %s", (target["id"],))
    audit(
        conn,
        actor,
        "knowledge_merge",
        "kg_entities",
        str(target["id"]),
        {
            "source": source["id"],
            "entries": len(moved),
            "kind": source["kind"],
            "target_kind": target["kind"],
        },
    )


RECLASSIFY_KINDS = ("property", "organization", "term", "person", "meeting")


def reclassify_knowledge(
    conn: Connection, actor: str, entity_id: int, kind: str, key_of: Callable[[str, str], str]
) -> int:
    """Show an entry as another kind: find or create an entry of ``kind`` with its
    name and merge it into that one. Returns the entry it now counts as.

    The wrong entry stays (merged), so later emails that repeat the AI's mistake
    still land under the right kind; Unmerge undoes it. A person found only by name
    (no address) can be created; merging into an existing person is better when
    the address is known. ``key_of(kind, name)`` is the knowledge base's key
    (ci_processing.knowledge.name_key), so the entry matches what processing finds."""
    if kind not in RECLASSIFY_KINDS:
        raise OperatorError(f"kind must be one of {', '.join(RECLASSIFY_KINDS)}")
    entry = _entity(conn, entity_id)
    if entry["merged_into"] is not None:
        entry = _entity(conn, entry["merged_into"])
    if entry["kind"] == "person":
        raise OperatorError("people are keyed by address; merge or hide them instead")
    if entry["kind"] == kind:
        raise OperatorError(f"entry {entry['id']} is already a {kind}")
    name = entry["name_override"] or entry["name"]
    key = key_of(kind, name)
    if not key:
        raise OperatorError("the entry has no usable name; rename it first")
    conn.execute(
        "INSERT INTO kg_entities (kind, key, name, name_override, updated_by, updated_at)"
        " VALUES (%s, %s, %s, %s, %s, now()) ON CONFLICT (kind, key) DO NOTHING",
        (kind, key, name, entry["name_override"], actor),
    )
    target = required(
        conn.execute(
            "SELECT id, merged_into, hidden FROM kg_entities WHERE kind = %s AND key = %s",
            (kind, key),
        ).fetchone()
    )
    if target["hidden"]:
        raise OperatorError(f"entry {target['id']} ({kind} {name!r}) is hidden; unhide it first")
    target_id = int(target["merged_into"] or target["id"])
    merge_knowledge(conn, actor, entry["id"], target_id)
    audit(
        conn,
        actor,
        "knowledge_reclassify",
        "kg_entities",
        str(entry["id"]),
        {"from_kind": entry["kind"], "to_kind": kind, "into": target_id},
    )
    return target_id


DETAIL_OF = {"person": "title", "term": "meaning", "organization": "domain"}


def set_knowledge_detail(conn: Connection, actor: str, entity_id: int, detail: str | None) -> None:
    """Set the detail every reader sees instead of what emails said: a person's title,
    a term's meaning or an organization's domain. None or empty: back to the value
    stated in the most messages. Needs migration 0020."""
    entry = _entity(conn, entity_id)
    if entry["merged_into"] is not None:
        entry = _entity(conn, entry["merged_into"])
    what = DETAIL_OF.get(entry["kind"])
    if what is None:
        raise OperatorError(f"a {entry['kind']} entry has no title, meaning or domain")
    cleaned = " ".join((detail or "").split()) or None
    if cleaned is not None and len(cleaned) > 200:
        raise OperatorError(f"keep the {what} under 200 characters")
    _touch(conn, actor, [entry["id"]], "detail_override = %s", (cleaned,))
    audit(
        conn,
        actor,
        "knowledge_set_detail",
        "kg_entities",
        str(entry["id"]),
        {"kind": entry["kind"], "field": what, "cleared": cleaned is None},
    )


MAX_MERGE = 200


def merge_knowledge_many(
    conn: Connection, actor: str, source_ids: list[int], target_id: int
) -> int:
    """Merge several entries into one (e.g. every spelling of a property), all or
    nothing: the caller commits only when every merge succeeded. Entries that are
    already the target, or already count as it, are skipped. Returns how many merged."""
    ids = list(dict.fromkeys(int(i) for i in source_ids))
    if not ids:
        raise OperatorError("select at least one entry to merge")
    if len(ids) > MAX_MERGE:
        raise OperatorError(f"merge at most {MAX_MERGE} entries at a time")
    target = _entity(conn, target_id)
    root = int(target["merged_into"] or target["id"])
    merged = 0
    for source_id in ids:
        source = _entity(conn, source_id)
        if source["id"] == root or source["merged_into"] == root:
            continue
        try:
            merge_knowledge(conn, actor, source_id, root)
        except OperatorError as exc:
            name = source["name_override"] or source["name"]
            raise OperatorError(f"#{source_id} {name}: {exc}") from exc
        merged += 1
    return merged


def unmerge_knowledge(conn: Connection, actor: str, entity_id: int) -> None:
    entry = _entity(conn, entity_id)
    if entry["merged_into"] is None:
        raise OperatorError(f"knowledge entry {entity_id} is not merged")
    _touch(conn, actor, [entity_id], "merged_into = NULL", ())
    audit(
        conn,
        actor,
        "knowledge_unmerge",
        "kg_entities",
        str(entity_id),
        {"was_merged_into": entry["merged_into"]},
    )


def hide_knowledge(conn: Connection, actor: str, entity_id: int, *, hidden: bool = True) -> None:
    """Hide an entry (and with it every fact naming it) from every reader, or show it again."""
    entry = _entity(conn, entity_id)
    _touch(conn, actor, [entity_id], "hidden = %s", (hidden,))
    audit(
        conn,
        actor,
        "knowledge_hide" if hidden else "knowledge_unhide",
        "kg_entities",
        str(entity_id),
        {"kind": entry["kind"]},
    )


def rename_knowledge(conn: Connection, actor: str, entity_id: int, name: str | None) -> None:
    """Set the name readers see (None or empty: back to the name emails use most)."""
    entry = _entity(conn, entity_id)
    cleaned = " ".join((name or "").split()) or None
    if cleaned is not None and len(cleaned) > 120:
        raise OperatorError("keep the name under 120 characters")
    _touch(conn, actor, [entity_id], "name_override = %s", (cleaned,))
    audit(
        conn,
        actor,
        "knowledge_rename",
        "kg_entities",
        str(entity_id),
        {"kind": entry["kind"], "cleared": cleaned is None},
    )
