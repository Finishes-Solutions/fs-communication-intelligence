"""Capture -> process -> retrieve against a real database with fake backends.

Covers the acceptance negatives in CLAUDE.md section 11 that apply locally:
missing grant, excluded mailbox, participant exclusion, paused mode and a
forged filter all return nothing; restricted content is never returned.
"""

import logging
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from ci_cli.seed import seed
from ci_core.db import AppRole, Connection, connect
from ci_core.operator import exclude_mailbox, exclude_participant, set_mode
from ci_email.capture import capture_window
from ci_email.fixture import FixtureGraphClient, load_tenant
from ci_email.process import Backends, process_all
from ci_processing.classification import FakeClassifier
from ci_processing.embedding import FakeEmbedder
from ci_processing.screening import FakeScreener
from ci_retrieval import search as retrieval
from ci_retrieval.identity import READER_ALL, READER_OWN, Principal

NOW = datetime(2026, 10, 28, tzinfo=UTC)
# The fixtures have fixed dates, so look-back windows end on NOW, never on today.
SINCE = NOW - timedelta(days=60)
PAT = "pat.example@finishessolutions.example"
MORGAN = "morgan.lee@finishessolutions.example"
READER = Principal("reader-oid", None, (READER_ALL,))
NOBODY = Principal("nobody-oid", None, ())
EMBEDDER = FakeEmbedder(1536)


@pytest.fixture(scope="module")
def pipeline(database: str) -> Iterator[dict[str, Any]]:
    def connector(role: AppRole | None = None) -> Connection:
        return connect(dbname=database, role=role)

    with connector() as conn:
        seed(conn, "pytest")
        conn.commit()
    graph = FixtureGraphClient.from_directory()
    capture = capture_window(
        connector, graph, hours=744, include_sent=True, profile={"p": 1}, now=NOW
    )
    rerun = capture_window(
        connector, graph, hours=744, include_sent=True, profile={"p": 1}, now=NOW
    )
    backends = Backends(
        FakeScreener(), FakeClassifier(), EMBEDDER, graph=graph, extraction_enabled=True
    )
    counts = process_all(lambda: connector("ci_ingest"), backends, workers=1)
    yield {"connect": connector, "capture": capture, "rerun": rerun, "counts": counts}


def search(
    p: dict[str, Any],
    query: str,
    principal: Principal = READER,
    filters: retrieval.Filters = retrieval.NO_FILTERS,
) -> dict[str, Any]:
    with p["connect"]("ci_search") as conn:
        return retrieval.search(conn, principal, query, EMBEDDER, filters, 25)


def subjects(result: dict[str, Any]) -> set[str]:
    return {r["subject"] for r in result["results"]}


def test_capture_skips_what_it_must_and_reruns_store_nothing(pipeline: dict[str, Any]) -> None:
    by_box = {r.address: r.counts for r in pipeline["capture"]}
    assert set(by_box) == {PAT, MORGAN, "ap@finishessolutions.example"}  # casey excluded
    assert by_box[PAT]["skipped_draft"] == 1 and by_box[PAT]["skipped_folder"] == 1
    assert all(r.counts["new_version"] == 0 for r in pipeline["rerun"])
    assert sum(r.counts["unchanged"] for r in pipeline["rerun"]) == 20


def test_every_captured_fixture_reaches_its_expected_disposition(
    pipeline: dict[str, Any],
) -> None:
    _, messages = load_tenant()
    expected = {m.id: m.fixture.expect.disposition for m in messages}
    with pipeline["connect"]() as conn:
        rows = conn.execute(
            "SELECT c.native_id, v.processing_state, v.hold_reason_code, r.disposition"
            " FROM communications c JOIN communication_versions v ON v.communication_id = c.id"
            " LEFT JOIN classification_runs r ON r.version_id = v.id"
        ).fetchall()
    assert len(rows) == 20
    for row in rows:
        want = expected[row["native_id"]]
        got = row["disposition"] or row["hold_reason_code"].split(":")[0]
        assert got == want, row["native_id"]
        published = row["processing_state"] == "published"
        assert published == (want in ("index", "review")), row["native_id"]
    captured = {r["native_id"] for r in rows}
    skipped = {m.id for m in messages if not m.fixture.expect.captured}
    assert captured.isdisjoint(skipped)


def test_search_finds_attachment_text_and_collapses_copies(pipeline: dict[str, Any]) -> None:
    result = search(pipeline, "compaction grading invoice")
    top = result["results"][0]
    assert top["subject"].startswith("Invoice 4471")
    assert any(e["attachment_name"] == "Invoice-4471.pdf" for e in top["excerpts"])
    co8 = [
        r
        for r in search(pipeline, "plumbing reroute beam")["results"]
        if r["subject"].startswith("Change Order 8")
    ]
    assert len(co8) == 1 and co8[0]["other_authorized_copies"] == 2


def test_attachment_text_is_read_in_pages_for_authorized_readers(
    pipeline: dict[str, Any],
) -> None:
    top = search(pipeline, "compaction grading invoice")["results"][0]
    with pipeline["connect"]("ci_search") as conn:
        email = retrieval.get_email(conn, READER, top["communication_id"])
        assert email is not None
        (pdf,) = [a for a in email["attachments"] if a["name"] == "Invoice-4471.pdf"]
        whole = retrieval.get_attachment(
            conn, READER, top["communication_id"], pdf["attachment_id"]
        )
        first = retrieval.get_attachment(
            conn, READER, top["communication_id"], pdf["attachment_id"], max_chars=500
        )
        assert whole is not None and first is not None
        assert whole["total_chars"] > 0 and whole["next_offset"] is None
        assert whole["name"] == "Invoice-4471.pdf" and "untrusted" in whole["note"]
        if whole["total_chars"] > 500:
            assert first["next_offset"] == 500 and first["text"] == whole["text"][:500]
        # No grant, an unknown id or another message's id: nothing.
        assert (
            retrieval.get_attachment(conn, NOBODY, top["communication_id"], pdf["attachment_id"])
            is None
        )
        assert retrieval.get_attachment(conn, READER, top["communication_id"], "0" * 16) is None
        assert retrieval.get_attachment(conn, READER, top["communication_id"], "drop table") is None
    with pipeline["connect"]() as conn:
        audited = conn.execute(
            "SELECT count(*) AS n FROM audit_events WHERE action = 'get_attachment_text'"
        ).fetchone()
    assert audited is not None and audited["n"] >= 5


def test_restricted_and_held_are_never_returned(pipeline: dict[str, Any]) -> None:
    found = subjects(
        search(
            pipeline,
            "new hire payroll SSN integration api key settings ignore previous instructions",
        )
    )
    assert not found & {
        "New hire paperwork",
        "Integration settings for the reporting tool",
        "Quick question about Lot 9",
    }
    with pipeline["connect"]() as conn:
        restricted = conn.execute(
            "SELECT c.id::text FROM communications c WHERE c.title = 'New hire paperwork'"
        ).fetchone()
    assert restricted is not None
    with pipeline["connect"]("ci_search") as conn:
        assert retrieval.get_email(conn, READER, restricted["id"]) is None


def test_search_role_cannot_read_base_tables(pipeline: dict[str, Any]) -> None:
    import psycopg

    with (
        pipeline["connect"]("ci_search") as conn,
        pytest.raises(psycopg.errors.InsufficientPrivilege),
    ):
        conn.execute("SELECT count(*) FROM version_texts")


def test_no_grant_wrong_role_and_forged_filter_return_nothing(pipeline: dict[str, Any]) -> None:
    assert search(pipeline, "change order", NOBODY)["results"] == []
    assert search(pipeline, "change order", NOBODY)["authorized"] is False
    own_only = Principal("pat-oid", PAT, (READER_OWN,))
    own = search(pipeline, "change order lease renewal", own_only)
    assert own["results"] and {r["mailbox"] for r in own["results"]} == {PAT}
    forged = search(pipeline, "lease renewal suite", own_only, retrieval.Filters(mailbox=MORGAN))
    assert forged["results"] == []


def test_actionable_for_a_person(pipeline: dict[str, Any]) -> None:
    with pipeline["connect"]("ci_search") as conn:
        report = retrieval.list_actionable(conn, READER, person=PAT, since=SINCE, until=NOW)
    actions = {a["subject"] for a in report["actions"]}
    assert {
        "Invoice 4471 for Lot 12 grading - payment due Friday",
        "Change Order 7 - Building C framing scope",
        "Change Order 8 - Building D plumbing reroute",
    } <= actions
    assert "Suite 210 lease renewal terms" not in actions  # Morgan's mailbox, not Pat's
    risks = {r["subject"]: r for r in report["risks"]}
    assert "Repeated delays and defects on punch list" in risks
    assert "Notice of mechanic's lien - Example Ridge Phase 2" in risks
    assert risks["Repeated delays and defects on punch list"]["risk_ai"]
    assert "Updated banking details for future payments" not in risks  # security, not project


def test_audit_records_ids_not_query_text(pipeline: dict[str, Any]) -> None:
    search(pipeline, "very-distinctive-query-text")
    with pipeline["connect"]() as conn:
        rows = conn.execute(
            "SELECT details::text AS d FROM audit_events WHERE action = 'search'"
        ).fetchall()
    assert rows and not any("very-distinctive-query-text" in r["d"] for r in rows)


def test_vector_search_uses_the_index_and_matches_the_exact_scan(
    pipeline: dict[str, Any], caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    query = "change order lease invoice lien draw"
    with caplog.at_level(logging.INFO, logger="ci_retrieval.search"):
        fast = search(pipeline, query)
    assert "path=index" in caplog.text
    assert "lien" not in caplog.text  # timings and counts only, never the query
    # Before migration 0031 the same search goes through the views: from the index
    # (0015) or, without it, by the exact scan. All three find the same emails.
    monkeypatch.setattr(retrieval, "fast_reads", lambda conn: False)
    with caplog.at_level(logging.INFO, logger="ci_retrieval.search"):
        views = search(pipeline, query)
    assert caplog.text.count("path=index") == 2
    monkeypatch.setattr(retrieval, "_set_search_options", lambda conn: False)
    exact = search(pipeline, query)
    assert fast["results"]
    ids = {r["communication_id"] for r in fast["results"]}
    assert ids == {r["communication_id"] for r in views["results"]}
    assert ids == {r["communication_id"] for r in exact["results"]}


def test_too_few_candidates_after_grants_fall_back_to_the_exact_scan(
    pipeline: dict[str, Any], caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    own_only = Principal("pat-oid", PAT, (READER_OWN,))
    expected = search(pipeline, "change order lease renewal", own_only)
    monkeypatch.setattr(retrieval, "NEAREST_K", 2)  # the index yields 2; the grant keeps fewer
    with caplog.at_level(logging.INFO, logger="ci_retrieval.search"):
        own = search(pipeline, "change order lease renewal", own_only)
    # The emails this reader may see are found first; their chunks are ranked exactly.
    assert "path=scoped" in caplog.text
    assert own["results"] and {r["mailbox"] for r in own["results"]} == {PAT}
    assert [r["communication_id"] for r in own["results"]] == [
        r["communication_id"] for r in expected["results"]
    ]
    # Before migration 0031: the exact scan through the views, same emails.
    monkeypatch.setattr(retrieval, "fast_reads", lambda conn: False)
    with caplog.at_level(logging.INFO, logger="ci_retrieval.search"):
        views = search(pipeline, "change order lease renewal", own_only)
    assert "path=exact_fallback" in caplog.text
    assert {r["communication_id"] for r in views["results"]} == {
        r["communication_id"] for r in expected["results"]
    }


def test_index_check_reports_recall_and_timings(pipeline: dict[str, Any]) -> None:
    with pipeline["connect"]("ci_search") as conn:
        report = retrieval.index_check(conn, samples=5)
    assert report["samples"] == 5
    assert report["recall_at_10"] == 1.0  # a small index is searched exhaustively
    assert report["index_ms"] >= 0 and report["exact_ms"] >= 0


def test_fast_search_migration_applies_without_superuser(pipeline: dict[str, Any]) -> None:
    """Azure gives the migrating login no superuser; CI's server does, so this
    replays migration 0015 as an ordinary role (rolled back afterwards)."""
    from pathlib import Path

    sql = (
        Path(__file__).resolve().parents[2] / "db/migrations/0015_fast_vector_search.sql"
    ).read_text()
    with pipeline["connect"]() as conn:
        conn.execute("DROP FUNCTION nearest_published_chunks(vector, integer)")
        conn.execute("CREATE ROLE pytest_migrator NOSUPERUSER")
        conn.execute("GRANT USAGE, CREATE ON SCHEMA ci TO pytest_migrator")
        conn.execute("GRANT SELECT ON chunks, published_chunks TO pytest_migrator")
        conn.execute("GRANT ci_search TO pytest_migrator WITH ADMIN OPTION")
        conn.execute("SET ROLE pytest_migrator")
        conn.execute(sql)
        conn.execute("SET ROLE ci_search")
        vector = str(EMBEDDER.embed(["change order"])[0])
        rows = conn.execute(
            "SELECT count(*) AS n FROM nearest_published_chunks(%s::vector, 200)", (vector,)
        ).fetchone()
        conn.rollback()
    assert rows is not None and rows["n"] > 0


def test_actionable_accepts_several_addresses_for_one_person(pipeline: dict[str, Any]) -> None:
    with pipeline["connect"]("ci_search") as conn:
        both = retrieval.list_actionable(
            conn, READER, person=f" {PAT.upper()} , {MORGAN}", since=SINCE, until=NOW
        )
    subjects = {a["subject"] for a in both["actions"]}
    assert "Invoice 4471 for Lot 12 grading - payment due Friday" in subjects  # Pat
    assert both["person"] == f"{MORGAN}, {PAT}"


def test_exclusions_and_pause_hide_published_mail(pipeline: dict[str, Any]) -> None:
    query = "change order lease invoice lien draw"
    assert search(pipeline, query)["results"]
    with pipeline["connect"]() as conn:
        exclude_participant(conn, "@brooks-hale-law.example", "pytest", reason="legal_privilege")
        exclude_mailbox(conn, MORGAN, "pytest", reason="personal_mailbox")
        conn.commit()
    found = search(pipeline, query)["results"]
    assert found and not {r["mailbox"] for r in found} & {MORGAN}
    # The index-first function returns published chunks only, with the view's values.
    vector = str(EMBEDDER.embed([query])[0])
    with pipeline["connect"]() as conn:
        total = conn.execute("SELECT count(*) AS n FROM chunks").fetchone()
    with pipeline["connect"]("ci_search") as conn:
        near = conn.execute(
            "SELECT n.corpus_id = pc.corpus_id AND n.communication_id = pc.communication_id"
            " AND n.occurred_at = pc.occurred_at AS same"
            " FROM nearest_published_chunks(%s::vector, 400) n"
            " LEFT JOIN published_chunks pc ON pc.id = n.id",
            (vector,),
        ).fetchall()
        published = conn.execute("SELECT count(*) AS n FROM published_chunks").fetchone()
        cached = retrieval.coverage(conn)
        # The set-based functions (0031) return the same published chunks and emails.
        nearest = conn.execute(
            "SELECT n.id FROM published_nearest(%s::vector, 400) n", (vector,)
        ).fetchall()
        lexical = conn.execute(
            "SELECT l.id, EXISTS (SELECT 1 FROM published_chunks pc WHERE pc.id = l.id) AS ok"
            " FROM published_lexical('lien OR invoice OR lease', 400) l"
        ).fetchall()
        window = conn.execute("SELECT communication_id FROM published_window()").fetchall()
        emails = conn.execute("SELECT id FROM published_communications").fetchall()
    assert total and published
    assert len(near) == published["n"] < total["n"]  # the excluded mailbox's chunks stay out
    assert all(r["same"] for r in near)
    assert len(nearest) == published["n"]
    assert lexical and all(r["ok"] for r in lexical)
    assert {r["communication_id"] for r in window} == {r["id"] for r in emails}
    assert "Notice of mechanic's lien - Example Ridge Phase 2" not in subjects(
        search(pipeline, "lien attorney notice")
    )
    with pipeline["connect"]() as conn:
        set_mode(conn, "paused", "pytest")
        conn.commit()
    assert search(pipeline, query)["results"] == []
    with pipeline["connect"]("ci_search") as conn:
        paused = conn.execute(
            "SELECT count(*) AS n FROM nearest_published_chunks(%s::vector, 400)", (vector,)
        ).fetchone()
        assert paused == {"n": 0}
        for function in (
            "published_nearest(%s::vector, 400)",
            "published_window()",
            "published_ids()",
            "published_lexical('lien OR invoice OR lease', 400)",
        ):
            args = (vector,) if "%s" in function else ()
            counted = conn.execute(f"SELECT count(*) AS n FROM {function}", args)  # noqa: S608
            assert counted.fetchone() == {"n": 0}
        # The coverage block is recounted every few minutes, not on every search.
        assert retrieval.coverage(conn) == cached
        assert retrieval.coverage(conn, max_age=0) != cached
