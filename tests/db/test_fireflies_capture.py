"""Fireflies capture against a real database with the synthetic fixture account.

Scope and mode fail closed, exclusions are applied before transcript text is
fetched, a re-run stores nothing, and captured meetings are not searchable.
"""

from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from typing import Any

import pytest

from ci_cli.seed import seed
from ci_core.db import AppRole, Connection, connect
from ci_core.operator import OperatorError, exclude_participant, set_mode
from ci_core.runtime import EmptyScopeError
from ci_fireflies import scope
from ci_fireflies.api import Throttled
from ci_fireflies.capture import capture_window
from ci_fireflies.fixture import FixtureFirefliesClient
from ci_processing.embedding import FakeEmbedder
from ci_retrieval import search as retrieval
from ci_retrieval.identity import READER_ALL, Principal

SINCE = datetime(2026, 10, 1, tzinfo=UTC)
UNTIL = datetime(2026, 11, 1, tzinfo=UTC)
PAT = "pat.example@finishessolutions.example"
MORGAN = "morgan.example@finishessolutions.example"
Connector = Callable[[AppRole | None], Connection]


@pytest.fixture(scope="module")
def connector(database: str) -> Iterator[Connector]:
    def connect_as(role: AppRole | None = None) -> Connection:
        return connect(dbname=database, role=role)

    with connect_as() as conn:
        seed(conn, "pytest")  # mode test, email only
        account = scope.ensure_account(conn, "fixture-fireflies-team")
        scope.sync_users(conn, FixtureFirefliesClient.from_directory(), account, "pytest")
        conn.commit()
    yield connect_as


def run(connector: Connector, client: FixtureFirefliesClient | None = None) -> dict[str, int]:
    return dict(
        capture_window(
            connector, client or FixtureFirefliesClient.from_directory(), since=SINCE, until=UNTIL
        )
    )


def meetings(connector: Connector) -> dict[str, dict[str, Any]]:
    with connector(None) as conn:
        rows = conn.execute(
            "SELECT c.native_id, c.title, c.duration_seconds, v.processing_state, v.id AS version,"
            " (SELECT count(*) FROM transcript_segments s WHERE s.version_id = v.id) AS segments"
            " FROM communications c JOIN communication_versions v ON v.communication_id = c.id"
            " WHERE c.kind = 'meeting'"
        ).fetchall()
    return {r["native_id"]: r for r in rows}


def test_capture_fails_closed_until_enabled_and_approved(connector: Connector) -> None:
    with pytest.raises(EmptyScopeError):  # fireflies is not an enabled source
        run(connector)
    with connector(None) as conn:
        assert scope.set_enabled(conn, "pytest", enabled=True) == ("email", "fireflies")
        conn.commit()
    with pytest.raises(EmptyScopeError):  # enabled, but nobody is approved
        run(connector)
    with connector(None) as conn:
        with pytest.raises(OperatorError):
            scope.approve_user(conn, "nobody@finishessolutions.example", "test", "pytest")
        scope.approve_user(conn, PAT, "test", "pytest")
        set_mode(conn, "paused", "pytest")
        conn.commit()
    with pytest.raises(EmptyScopeError):  # paused
        run(connector)
    with connector(None) as conn:
        set_mode(conn, "production", "pytest")
        conn.commit()
    with pytest.raises(EmptyScopeError):  # approved for test only
        run(connector)
    with connector(None) as conn:
        set_mode(conn, "test", "pytest")
        conn.commit()
    assert meetings(connector) == {}


def test_exclusion_is_applied_before_the_transcript_is_fetched(connector: Connector) -> None:
    with connector(None) as conn:
        exclude_participant(conn, "@excluded-counsel.example", "pytest", reason="legal_privilege")
        conn.commit()
    client = FixtureFirefliesClient.from_directory()
    counts = run(connector, client)
    # In the window: Pat's OAC meeting, Morgan's (not approved), the counsel call
    # (excluded domain) and the lender's meeting that Pat hosted.
    assert counts == {
        "listed": 4,
        "new_version": 2,
        "out_of_scope": 1,
        "excluded_participant_or_item": 1,
    }
    assert sorted(client.fetched) == ["FFSYNTH0001", "FFSYNTH0004"]
    stored = meetings(connector)
    assert set(stored) == {"FFSYNTH0001", "FFSYNTH0004"}
    oac = stored["FFSYNTH0001"]
    assert (oac["segments"], oac["duration_seconds"], oac["processing_state"]) == (
        6,
        1890,
        "fetched",
    )


def test_people_segments_and_summary_are_stored(connector: Connector) -> None:
    version = meetings(connector)["FFSYNTH0001"]["version"]
    with connector(None) as conn:
        people = conn.execute(
            "SELECT cp.role, p.provider, p.provider_identity FROM communication_participants cp"
            " JOIN participants p ON p.id = cp.participant_id"
            " JOIN communication_versions v ON v.communication_id = cp.communication_id"
            " WHERE v.id = %s",
            (version,),
        ).fetchall()
        segments = conn.execute(
            "SELECT seq, speaker_label, participant_id IS NOT NULL AS known, start_ms"
            " FROM transcript_segments WHERE version_id = %s ORDER BY seq",
            (version,),
        ).fetchall()
        summary = conn.execute(
            "SELECT content FROM version_texts WHERE version_id = %s"
            " AND text_kind = 'provider_summary'",
            (version,),
        ).fetchone()
    found = {(p["role"], p["provider_identity"]) for p in people}
    assert ("organizer", PAT) in found and ("attendee", "jordan@vendor-framing.example") in found
    assert ("speaker", "speaker:jordan vendor") in found
    assert not any("speaker 3" in identity for _, identity in found)  # unnamed: not guessed
    assert [s["seq"] for s in segments] == list(range(6)) and segments[1]["start_ms"] == 5000
    assert segments[3] == {
        "seq": 3,
        "speaker_label": "Speaker 3",
        "known": False,
        "start_ms": 15000,
    }
    assert summary is not None and "Action items:" in summary["content"]


def test_rerun_stores_nothing_and_an_edit_is_a_new_version(connector: Connector) -> None:
    assert run(connector)["unchanged"] == 2
    client = FixtureFirefliesClient.from_directory()
    client.transcripts["FFSYNTH0004"]["sentences"][0]["text"] = (
        "Thanks for joining the draw review."
    )
    counts = run(connector, client)
    assert (counts["new_version"], counts["unchanged"]) == (1, 1)
    with connector(None) as conn:
        versions = conn.execute(
            "SELECT count(*) AS n FROM communication_versions v JOIN communications c"
            " ON c.id = v.communication_id WHERE c.native_id = 'FFSYNTH0004'"
        ).fetchone()
    assert versions == {"n": 2}


def test_a_failed_transcript_does_not_stop_the_rest(connector: Connector) -> None:
    client = FixtureFirefliesClient.from_directory()
    client.fail_ids["FFSYNTH0001"] = Throttled(600)
    counts = run(connector, client)
    assert counts == {
        "listed": 4,
        "out_of_scope": 1,
        "excluded_participant_or_item": 1,
        "error_Throttled": 1,
        "unchanged": 1,
    }


def test_users_no_longer_listed_or_unapproved_are_not_captured(connector: Connector) -> None:
    client = FixtureFirefliesClient.from_directory()
    with connector(None) as conn:
        scope.approve_user(conn, MORGAN, "test", "pytest")
        account = scope.ensure_account(conn, "fixture-fireflies-team")
        client.users = [u for u in client.users if u.email != MORGAN]
        assert scope.sync_users(conn, client, account, "pytest")["paused"] == 1
        assert [s.address for s in scope.eligible_users(conn)] == [PAT]
        conn.rollback()


def test_captured_meetings_are_not_searchable(connector: Connector) -> None:
    reader = Principal("reader-oid", None, (READER_ALL,))
    with connector("ci_search") as conn:
        result = retrieval.search(
            conn, reader, "framing inspection", FakeEmbedder(1536), retrieval.NO_FILTERS, 25
        )
        visible = conn.execute(
            "SELECT count(*) AS n FROM published_communications WHERE kind = 'meeting'"
        ).fetchone()
    assert result["results"] == [] and visible == {"n": 0}
    with connector(None) as conn:  # the meetings corpus has no reader grant
        grants = conn.execute(
            "SELECT count(*) AS n FROM access_grants g JOIN corpora c ON c.id = g.corpus_id"
            " WHERE c.corpus_key = %s",
            (scope.CORPUS_KEY,),
        ).fetchone()
    assert grants == {"n": 0}
