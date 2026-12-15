"""Migration 0042 and the sender column in the action rule: the same answers as the
views they replace. Synthetic fixtures only; how fast each is was measured on the dev
server (docs/DEPLOY_AZURE.md, "Search speed")."""

from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from test_fast_reads import NOW, PAT, READERS, stack  # noqa: F401
from test_outlook_links import MORGAN_LINK, TITLE
from test_pipeline import MORGAN

from ci_retrieval import search as retrieval

AP = "ap@finishessolutions.example"
SIGNATURE = "ci.own_copy_links(uuid[], text)"
BY_VIEWS = (
    "SELECT src.communication_id::text AS id, min(pc.source_url) AS link"
    " FROM published_email_messages src"
    " JOIN published_email_messages mine ON mine.internet_message_id = src.internet_message_id"
    "  AND lower(mine.mailbox_address) = %s"
    " JOIN published_communications pc ON pc.id = mine.communication_id"
    " WHERE src.communication_id = ANY(%s::uuid[]) GROUP BY src.communication_id"
)
BY_FUNCTION = (
    "SELECT communication_id::text AS id, source_url AS link FROM own_copy_links(%s::uuid[], %s)"
)


def _ids(conn: Any, title: str | None = None) -> list[str]:
    return [
        r["id"]
        for r in conn.execute(
            "SELECT id::text AS id FROM published_communications"
            " WHERE %(t)s::text IS NULL OR title = %(t)s",
            {"t": title},
        ).fetchall()
    ]


@pytest.mark.parametrize("me", [PAT, MORGAN, AP, "nobody@finishessolutions.example"])
def test_own_copy_links_match_the_views(stack: Any, me: str) -> None:  # noqa: F811
    with stack("ci_search") as conn:
        ids = _ids(conn)
        views = {r["id"]: r["link"] for r in conn.execute(BY_VIEWS, (me, ids)).fetchall()}
        rows = conn.execute(BY_FUNCTION, (ids, me.upper())).fetchall()
        conn.rollback()
    assert {r["id"]: r["link"] for r in rows} == views
    assert len(rows) == len(views)
    assert bool(views) == (not me.startswith("nobody"))


def test_a_withdrawn_copy_gives_no_link(stack: Any) -> None:  # noqa: F811
    """Neither a withdrawn copy of the reader's nor a withdrawn listed email."""
    with stack(None) as conn:
        ids = _ids(conn, TITLE)
        assert len(ids) > 1
        before = conn.execute(BY_FUNCTION, (ids, MORGAN)).fetchall()
        assert before and all(MORGAN_LINK in r["link"] for r in before)
        mine = conn.execute(
            "SELECT communication_id::text AS id FROM published_email_messages"
            " WHERE communication_id = ANY(%s::uuid[]) AND mailbox_address = %s",
            (ids, MORGAN),
        ).fetchone()
        assert mine
        conn.execute(
            "UPDATE communications SET active_version_id = NULL WHERE id = %s", (mine["id"],)
        )
        assert conn.execute(BY_FUNCTION, (ids, MORGAN)).fetchall() == []
        left = {r["id"] for r in conn.execute(BY_FUNCTION, (ids, PAT)).fetchall()}
        assert left == set(ids) - {mine["id"]}
        conn.rollback()


def test_only_the_search_role_may_call_own_copy_links(stack: Any) -> None:  # noqa: F811
    with stack(None) as conn:
        allowed = {
            role: conn.execute(
                "SELECT has_function_privilege(%s, %s, 'EXECUTE') AS ok", (role, SIGNATURE)
            ).fetchone()["ok"]
            for role in ("ci_search", "ci_ingest", "ci_operator", "public")
        }
        conn.rollback()
    assert allowed == {
        "ci_search": True, "ci_ingest": False, "ci_operator": False, "public": False,
    }  # fmt: skip


def test_links_are_the_same_before_the_migration(
    stack: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    answers = []
    for applied in (True, False):
        with monkeypatch.context() as patch, stack("ci_search") as conn:
            assert retrieval._own_copy_lookup(conn)
            if not applied:
                patch.setattr(retrieval, "_own_copy_lookup", lambda conn: False)
            found = retrieval.list_email(conn, READERS["limited"], retrieval.NO_FILTERS, 100)
            answers.append([(i["communication_id"], i["web_link"]) for i in found["results"]])
    assert answers[0] == answers[1]
    assert any(link for _, link in answers[0])


@pytest.mark.parametrize("days", [1, 7, 31, 32, 400])
@pytest.mark.parametrize("ends", [0, 3])
def test_a_period_with_both_ends_gives_the_views_emails(
    stack: Any,  # noqa: F811
    days: int,
    ends: int,
) -> None:
    """Up to 31 days the ids are read first; from 32 days as before."""
    until = NOW - timedelta(days=ends)
    since = until - timedelta(days=days)
    with stack("ci_search") as conn:
        window = [
            r["id"]
            for r in conn.execute(
                "SELECT communication_id::text AS id FROM published_window(%s, %s)",
                (since, until),
            ).fetchall()
        ]
        views = conn.execute(
            "SELECT pc.id::text AS id FROM published_communications pc"
            " JOIN published_email_messages em ON em.communication_id = pc.id"
            " WHERE pc.occurred_at >= %s AND pc.occurred_at < %s",
            (since, until),
        ).fetchall()
        conn.rollback()
    assert sorted(window) == sorted(r["id"] for r in views)
    assert window or days < 31  # the fixtures have no email in the last days


def test_automated_senders_and_the_persons_own_mail_are_never_actions(
    stack: Any,  # noqa: F811
) -> None:
    """The rule reads the row's own sender: an automated sender or the person asked
    about drops the email, an email without a sender stays."""
    since = NOW - timedelta(days=366)

    def actions(conn: Any, person: str | None = None) -> dict[str, str]:
        auth = retrieval.authorize(conn, READERS["all"])
        people = [person] if person else None
        rows = retrieval._listing_rows(
            conn, auth, retrieval.Filters(since=since), retrieval.ACTION_RULE_WHERE,
            retrieval.action_rule_params(people), 100, None, retrieval.ACTION_LABELS, None,
        )  # fmt: skip
        return {r["communication_id"]: r["sender"] for r in rows}

    with stack(None) as conn:
        before = actions(conn)
        assert before
        cid, sender = next(iter(before.items()))
        same = {c for c, s in before.items() if s == sender}
        conn.execute("SAVEPOINT s")
        conn.execute(
            "UPDATE participants SET email_normalized = 'no-reply@vendor.example'"
            " WHERE email_normalized = %s", (sender,),
        )  # fmt: skip
        assert set(actions(conn)) == set(before) - same
        conn.execute("ROLLBACK TO SAVEPOINT s")
        conn.execute(
            "DELETE FROM communication_participants WHERE communication_id = %s AND role = 'from'",
            (cid,),
        )
        assert actions(conn)[cid] is None
        assert sender not in actions(conn, sender).values()
        conn.rollback()


def test_the_migration_applies_without_superuser(stack: Any) -> None:  # noqa: F811
    """As for 0031: Azure gives the migrating login no superuser."""
    path = Path(__file__).resolve().parents[2] / "db/migrations/0042_own_copies_and_periods.sql"
    with stack(None) as conn:
        conn.execute(f"DROP FUNCTION {SIGNATURE}")
        conn.execute(
            "DROP FUNCTION published_window(timestamptz, timestamptz, uuid[], text, text, text,"
            " text, text)"
        )
        conn.execute("CREATE ROLE pytest_migrator_42 NOSUPERUSER")
        conn.execute("GRANT USAGE, CREATE ON SCHEMA ci TO pytest_migrator_42")
        conn.execute("GRANT SELECT ON ALL TABLES IN SCHEMA ci TO pytest_migrator_42")
        conn.execute("GRANT EXECUTE ON ALL FUNCTIONS IN SCHEMA ci TO pytest_migrator_42")
        conn.execute("GRANT ci_search TO pytest_migrator_42 WITH ADMIN OPTION")
        conn.execute("SET ROLE pytest_migrator_42")
        conn.execute(path.read_text())
        conn.execute("GRANT EXECUTE ON ALL FUNCTIONS IN SCHEMA ci TO ci_search")
        conn.execute("SET ROLE ci_search")
        links = conn.execute(BY_FUNCTION, (_ids(conn), PAT)).fetchall()
        window = conn.execute(
            "SELECT count(*) AS n FROM published_window(%s, %s)", (NOW - timedelta(days=31), NOW)
        ).fetchone()
        conn.rollback()
    assert links and window["n"] > 0
