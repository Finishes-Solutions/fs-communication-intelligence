"""Which Fireflies users are captured: inventory, approval and the eligible set.

Same rules as mailboxes (``ci_core.runtime``), and they fail closed: a user is
captured only when the mode is not paused, ``fireflies`` is an enabled provider
of the active revision, the connection is enabled, the scope is ``enrolled`` and
approved for the active dataset, and no active scope exclusion exists. An empty
eligible set refuses capture instead of meaning "everyone".
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from typing import Any, Literal

from ci_core.db import Connection, required
from ci_core.operator import OperatorError, audit
from ci_core.runtime import EligibleScope, EmptyScopeError, active_config
from ci_fireflies.api import FirefliesClient

PROVIDER = "fireflies"
SCOPE_KIND = "fireflies_user"
CORPUS_KEY = "fireflies-meetings"
POLICY_VERSION = "fireflies-inventory-v1"
Dataset = Literal["test", "production"]


@dataclass(frozen=True)
class Account:
    connection_id: str
    corpus_id: str


def ensure_account(conn: Connection, account_ref: str, *, enabled: bool = True) -> Account:
    """The Fireflies connection and its corpus. The corpus gets no reader grant
    here: who may read meetings is a separate, explicit decision."""
    connection = required(
        conn.execute(
            "INSERT INTO source_connections (provider, account_ref, display_name, enabled)"
            " VALUES ('fireflies', %s, 'Fireflies', %s)"
            " ON CONFLICT (provider, account_ref) DO UPDATE SET enabled = EXCLUDED.enabled"
            " RETURNING id::text",
            (account_ref, enabled),
        ).fetchone()
    )["id"]
    corpus = required(
        conn.execute(
            "INSERT INTO corpora (corpus_key, description)"
            " VALUES (%s, 'Meetings recorded by Fireflies')"
            " ON CONFLICT (corpus_key) DO UPDATE SET corpus_key = EXCLUDED.corpus_key"
            " RETURNING id::text",
            (CORPUS_KEY,),
        ).fetchone()
    )["id"]
    return Account(connection, corpus)


def sync_users(
    conn: Connection, client: FirefliesClient, account: Account, actor: str
) -> dict[str, int]:
    """Upsert one scope per Fireflies user the key lists. New users are not approved.
    A user no longer listed is set to ``paused`` and is not captured."""
    states: Counter[str] = Counter()
    seen: list[str] = []
    for user in client.list_users():
        excluded = conn.execute(
            "SELECT 1 FROM exclusions WHERE exclusion_kind = 'scope' AND revoked_at IS NULL"
            " AND scope_kind = %s AND native_scope_id = %s",
            (SCOPE_KIND, user.user_id),
        ).fetchone()
        state, reason = (
            ("excluded_by_rule", "operator_exclusion") if excluded else ("enrolled", None)
        )
        states[state] += 1
        seen.append(user.user_id)
        scope_id = required(
            conn.execute(
                """
            INSERT INTO source_scopes (connection_id, scope_kind, native_scope_id, display_label,
                                       corpus_id, scope_state, state_reason_code,
                                       state_checked_at, policy_version)
            VALUES (%s, %s, %s, %s, %s, %s, %s, now(), %s)
            ON CONFLICT (connection_id, scope_kind, native_scope_id) DO UPDATE
               SET display_label = EXCLUDED.display_label, scope_state = EXCLUDED.scope_state,
                   state_reason_code = EXCLUDED.state_reason_code,
                   state_checked_at = EXCLUDED.state_checked_at
            RETURNING id::text
            """,
                (
                    account.connection_id,
                    SCOPE_KIND,
                    user.user_id,
                    user.name or user.email,
                    account.corpus_id,
                    state,
                    reason,
                    POLICY_VERSION,
                ),
            ).fetchone()
        )["id"]
        conn.execute(
            """
            INSERT INTO fireflies_users (scope_id, user_id, email, display_name, is_admin)
            VALUES (%s, %s, %s, %s, %s)
            ON CONFLICT (scope_id) DO UPDATE
               SET email = EXCLUDED.email, display_name = EXCLUDED.display_name,
                   is_admin = EXCLUDED.is_admin, last_inventory_at = now()
            """,
            (scope_id, user.user_id, user.email, user.name, user.is_admin),
        )
    gone = conn.execute(
        "UPDATE source_scopes SET scope_state = 'paused', state_reason_code = 'not_listed',"
        " state_checked_at = now() WHERE connection_id = %s AND scope_kind = %s"
        " AND NOT (native_scope_id = ANY(%s)) AND scope_state <> 'paused' RETURNING 1",
        (account.connection_id, SCOPE_KIND, seen),
    ).fetchall()
    if gone:
        states["paused"] += len(gone)
    audit(
        conn,
        actor,
        "inventory_sync",
        "source_connection",
        account.connection_id,
        {"provider": PROVIDER, "states": dict(states)},
        actor_type="service",
    )
    return dict(states)


def list_users(conn: Connection) -> list[dict[str, Any]]:
    return conn.execute(
        """
        SELECT u.email, u.display_name, u.is_admin, s.scope_state, s.test_approved,
               s.production_approved,
               EXISTS (SELECT 1 FROM exclusions e
                       WHERE e.exclusion_kind = 'scope' AND e.revoked_at IS NULL
                         AND e.scope_kind = s.scope_kind
                         AND e.native_scope_id = s.native_scope_id) AS excluded
        FROM fireflies_users u JOIN source_scopes s ON s.id = u.scope_id
        ORDER BY u.email
        """
    ).fetchall()


def approve_user(
    conn: Connection, email: str, dataset: Dataset, actor: str, *, revoke: bool = False
) -> None:
    """Set or clear the dataset approval of one Fireflies user. An exclusion still wins."""
    row = conn.execute(
        "SELECT scope_id::text FROM fireflies_users WHERE email = %s", (email.strip().lower(),)
    ).fetchone()
    if row is None:
        raise OperatorError(f"no Fireflies user {email}; run: ci fireflies users")
    column = {"test": "test_approved", "production": "production_approved"}[dataset]
    conn.execute(
        f"UPDATE source_scopes SET {column} = %s, approved_by = %s, approved_at = now()"  # noqa: S608
        " WHERE id = %s",
        (not revoke, actor, row["scope_id"]),
    )
    audit(
        conn,
        actor,
        "scope_unapprove" if revoke else "scope_approve",
        "source_scope",
        row["scope_id"],
        {"dataset": dataset, "provider": PROVIDER},
    )


def set_enabled(conn: Connection, actor: str, *, enabled: bool) -> tuple[str, ...]:
    """Add or remove ``fireflies`` in a new active revision. The mode is unchanged."""
    previous = required(
        conn.execute(
            "SELECT revision, mode, enabled_providers FROM runtime_config WHERE is_active"
            " FOR UPDATE"
        ).fetchone()
    )
    providers = [p for p in previous["enabled_providers"] if p != PROVIDER]
    if enabled:
        providers.append(PROVIDER)
    if sorted(providers) == sorted(previous["enabled_providers"]):
        return tuple(providers)
    conn.execute("UPDATE runtime_config SET is_active = false WHERE is_active")
    row = required(
        conn.execute(
            "INSERT INTO runtime_config (mode, enabled_providers, is_active, activated_at,"
            " activated_by, notes) VALUES (%s, %s, true, now(), %s, %s) RETURNING revision",
            (previous["mode"], providers, actor, f"fireflies {'on' if enabled else 'off'}"),
        ).fetchone()
    )
    audit(
        conn,
        actor,
        "provider_change",
        "runtime_config",
        str(row["revision"]),
        {"provider": PROVIDER, "enabled": enabled},
    )
    return tuple(providers)


def eligible_users(conn: Connection) -> list[EligibleScope]:
    """Fireflies users capture may read under the active revision ([] when paused or off)."""
    config = active_config(conn)
    if config.dataset is None or PROVIDER not in config.enabled_providers:
        return []
    approved = "test_approved" if config.dataset == "test" else "production_approved"
    rows = conn.execute(
        f"""
        SELECT s.id::text AS scope_id, s.connection_id::text AS connection_id,
               s.native_scope_id, u.email AS address
        FROM source_scopes s
        JOIN source_connections c ON c.id = s.connection_id AND c.enabled
                                 AND c.provider = 'fireflies'
        JOIN fireflies_users u ON u.scope_id = s.id
        WHERE s.scope_kind = 'fireflies_user' AND s.scope_state = 'enrolled' AND s.{approved}
          AND NOT EXISTS (SELECT 1 FROM exclusions e
                          WHERE e.exclusion_kind = 'scope' AND e.revoked_at IS NULL
                            AND e.scope_kind = s.scope_kind
                            AND e.native_scope_id = s.native_scope_id)
        ORDER BY u.email
        """  # noqa: S608 - the column name is one of two literals above
    ).fetchall()
    return [EligibleScope(**row) for row in rows]


def require_capture_scope(conn: Connection) -> list[EligibleScope]:
    scopes = eligible_users(conn)
    if not scopes:
        raise EmptyScopeError(
            f"mode {active_config(conn).mode} selects no Fireflies users; capture refuses to run"
        )
    return scopes
