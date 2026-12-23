"""Migration 0060: the faster reads give the answers of the reads they replace, for every
kind of reader. Synthetic fixtures only; times on the dev server are in
docs/DEPLOY_AZURE.md, "Search speed"."""

# ruff: noqa: S608 - the statements are put together from constants

from datetime import timedelta
from typing import Any

import pytest
from test_fast_reads import NOW, PAT, READERS, stack  # noqa: F401

from ci_retrieval import files, knowledge, reports
from ci_retrieval import search as retrieval

SINCE = NOW - timedelta(days=366)
NEW = {
    "tally": "ci.published_tally(timestamptz, timestamptz, text, text, text, text, text[], text[])",
    "files": "ci.published_files_named(timestamptz, timestamptz, text)",
    "mentions": "ci.published_kg_mentions_of(bigint[], bigint, text[], timestamptz)",
}


@pytest.fixture(autouse=True)
def fixture_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(retrieval, "utcnow", lambda: NOW)


def _spellings(conn: Any, column: str) -> list[str]:
    return [
        r["name"]
        for r in conn.execute(
            f"SELECT DISTINCT unnest({column}) AS name FROM published_window(NULL, NULL) ORDER BY 1"
        ).fetchall()
    ]


@pytest.mark.parametrize("reader", list(READERS))
@pytest.mark.parametrize("group_by", reports.GROUPS)
def test_counts_match_the_full_read(
    stack: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    reader: str,
    group_by: str,
) -> None:
    with stack("ci_search") as conn:
        name = _spellings(conn, "properties")[0]
        entity = _spellings(conn, "entities")[0]
        conn.rollback()
    cases = [
        retrieval.Filters(),
        retrieval.Filters(since=SINCE, until=NOW),
        retrieval.Filters(mailbox=PAT),
        retrieval.Filters(property=name[:6]),
        retrieval.Filters(entity=entity[:6]),
        retrieval.Filters(sender=PAT, since=SINCE),
        retrieval.Filters(label="project_risk"),
    ]
    used: list[bool] = []
    real = reports._tally
    answers = []
    for slim in (True, False):
        with monkeypatch.context() as patch, stack("ci_search") as conn:

            def tally(*args: Any, slim: bool = slim) -> Any:
                found = real(*args) if slim else None
                used.append(found is not None)
                return found

            patch.setattr(reports, "_tally", tally)
            answers.append(
                [
                    reports.report_groups(conn, READERS[reader], "messages", group_by, f)
                    for f in cases
                ]
            )
            conn.rollback()
    assert answers[0] == answers[1]
    # A label filter keeps the read that starts from the label.
    assert used == ([] if reader == "nobody" else [True] * 6 + [False] * 6)
    assert any(a["groups"] for a in answers[0]) == (reader != "nobody") or reader == "risk_only"


@pytest.mark.parametrize("reader", list(READERS))
@pytest.mark.parametrize(
    "words", ["invoice", "pdf", "finishessolutions", "%", "a_b", "no such file"]
)
def test_files_by_name_match_the_full_read(
    stack: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    reader: str,
    words: str,
) -> None:
    answers = []
    for named in (True, False):
        with monkeypatch.context() as patch, stack("ci_search") as conn:
            assert files._by_name(conn)
            if not named:
                patch.setattr(files, "_by_name", lambda conn: False)
            listed = files.list_files(conn, READERS[reader], since=SINCE, q=words, limit=50)
            folders = files.file_folders(conn, READERS[reader], "company", since=SINCE, q=words)
            conn.rollback()
            answers.append((listed["files"], folders["folders"]))
    assert answers[0] == answers[1]
    if words == "pdf" and reader == "all":
        assert answers[0][0]
    if words in ("%", "no such file") or reader == "nobody":
        assert answers[0][0] == []  # a wildcard is looked for as written


@pytest.mark.parametrize("reader", ["all", "own", "limited", "nobody"])
def test_a_profile_names_only_what_the_reader_may_see(stack: Any, reader: str) -> None:  # noqa: F811
    """Related entries and their counts, compared with the mentions read directly."""
    with stack("ci_search") as conn:
        who = READERS[reader]
        everyone = knowledge.find_knowledge(conn, READERS["all"], None)["results"]
        assert everyone
        auth = retrieval.authorize(conn, who)
        params = retrieval._params(auth, retrieval.NO_FILTERS)
        for entry in everyone:
            i = entry["entity_id"]
            rows = conn.execute(
                "WITH m AS (SELECT DISTINCT km.entity_id, km.msg, km.written"
                "  FROM published_kg_mentions_of(NULL, %(near)s) km"
                f"  WHERE {retrieval._AUTH.format(a='km')})"
                " SELECT entity_id, count(DISTINCT msg) AS shared, array_agg(written) AS names"
                " FROM m GROUP BY 1",
                params | {"near": i},
            ).fetchall()
            seen = {} if auth.empty else {r["entity_id"]: r for r in rows}
            profile = knowledge.get_profile(conn, who, entity_id=i)
            if i not in seen:
                assert profile is None or not profile.get("related")
                continue
            assert profile
            assert len(profile["related"]) == min(15, len(seen) - 1)
            for other in profile["related"]:
                row = seen[other["entity_id"]]
                assert other["name"] in row["names"]
                assert other["shared_messages"] == row["shared"]
        conn.rollback()


def test_only_the_search_role_may_call_the_new_functions(stack: Any) -> None:  # noqa: F811
    with stack(None) as conn:
        for signature in NEW.values():
            allowed = {
                role: conn.execute(
                    "SELECT has_function_privilege(%s, %s, 'EXECUTE') AS ok", (role, signature)
                ).fetchone()["ok"]
                for role in ("ci_search", "ci_ingest", "ci_operator", "public")
            }
            assert allowed == {
                "ci_search": True, "ci_ingest": False, "ci_operator": False, "public": False,
            }, signature  # fmt: skip
        conn.rollback()


def test_a_withdrawn_email_leaves_the_new_reads(stack: Any) -> None:  # noqa: F811
    with stack(None) as conn:
        listed = "SELECT communication_id AS id FROM published_files_named(NULL, NULL, 'pdf')"
        counted = (
            "SELECT communication_id AS id"
            " FROM published_tally(NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL)"
        )
        first = conn.execute(listed).fetchone()["id"]
        assert first in {r["id"] for r in conn.execute(counted).fetchall()}
        conn.execute("UPDATE communications SET active_version_id = NULL WHERE id = %s", (first,))
        for query in (listed, counted):
            assert first not in {r["id"] for r in conn.execute(query).fetchall()}
        conn.rollback()


def test_before_the_migration_the_old_reads_answer(stack: Any) -> None:  # noqa: F811
    with stack(None) as conn:
        for name in ("tally", "files"):
            conn.execute(f"DROP FUNCTION {NEW[name]}")
        assert reports._tally(conn, "month", retrieval.NO_FILTERS) is None
        assert not files._by_name(conn)
        assert reports.report_groups(conn, READERS["all"], "messages", "month")["groups"]
        assert files.list_files(conn, READERS["all"], since=SINCE, q="pdf")["files"]
        conn.rollback()
