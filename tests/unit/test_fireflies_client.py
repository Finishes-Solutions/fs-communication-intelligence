"""The Fireflies GraphQL client against recorded-shape responses (httpx MockTransport),
and the normalizer. These pin our handling; they cannot prove the live API answers
in these shapes. The first real capture does that."""

import json
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from ci_fireflies import capture
from ci_fireflies.api import FirefliesError, Throttled, TranscriptNotFound, Unauthorized
from ci_fireflies.fixture import FixtureFirefliesClient
from ci_fireflies.http import PAGE, HttpFirefliesClient

SINCE = datetime(2026, 10, 1, tzinfo=UTC)


def client(handler: Any, sleeps: list[float] | None = None) -> HttpFirefliesClient:
    return HttpFirefliesClient(
        "synthetic-key",
        client=httpx.Client(transport=httpx.MockTransport(handler)),
        sleep=(sleeps if sleeps is not None else []).append,
    )


def data(payload: dict[str, Any]) -> httpx.Response:
    return httpx.Response(200, json={"data": payload})


def test_key_is_sent_as_bearer_and_users_are_normalized() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"] == "Bearer synthetic-key"
        return data({"users": [{"user_id": "u1", "email": "Pat@Example.com", "is_admin": True}]})

    (user,) = client(handler).list_users()
    assert (user.email, user.is_admin, user.name) == ("pat@example.com", True, None)


def test_a_full_page_splits_the_window_and_ids_are_listed_once() -> None:
    calls: list[tuple[str, str, int]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        v = json.loads(request.content)["variables"]
        calls.append((v["from"], v["to"], v["skip"]))
        whole = v["from"].startswith("2026-10-01") and v["to"].startswith("2026-10-03")
        if whole:  # a full page: cannot be trusted to be everything
            return data({"transcripts": [{"id": f"t{i}"} for i in range(PAGE)]})
        first_half = v["from"].startswith("2026-10-01")
        ids = ["t1", "t2", "a"] if first_half else ["t2", "b"]
        return data({"transcripts": [{"id": i} for i in ids]})

    listed = list(client(handler).list_transcripts(since=SINCE, until=SINCE + timedelta(days=2)))
    assert [t["id"] for t in listed] == ["t1", "t2", "a", "b"]
    assert calls[0] == ("2026-10-01T00:00:00.000Z", "2026-10-03T00:00:00.000Z", 0)
    assert len(calls) == 3


def test_the_smallest_window_pages_with_skip() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        skip = json.loads(request.content)["variables"]["skip"]
        count = PAGE if skip == 0 else 3
        return data({"transcripts": [{"id": f"s{skip + i}"} for i in range(count)]})

    listed = list(client(handler).list_transcripts(since=SINCE, until=SINCE + timedelta(minutes=5)))
    assert len(listed) == PAGE + 3


def test_rate_limit_waits_then_gives_up() -> None:
    answers = [httpx.Response(429, headers={"Retry-After": "7"}), data({"users": []})]
    sleeps: list[float] = []
    assert client(lambda _r: answers.pop(0), sleeps).list_users() == []
    assert sleeps == [7.0]

    def limited(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"errors": [{"code": "too_many_requests"}]})

    with pytest.raises(Throttled):
        client(limited, sleeps).list_users()
    with pytest.raises(Throttled):  # a long pause is the caller's decision
        client(lambda _r: httpx.Response(429, headers={"Retry-After": "3600"})).list_users()


def test_errors_carry_codes_never_messages() -> None:
    def error(code: str) -> Any:
        body = {"errors": [{"message": "secret meeting title", "extensions": {"code": code}}]}
        return lambda _r: httpx.Response(200, json=body)

    with pytest.raises(Unauthorized):
        client(error("auth_failed")).list_users()
    with pytest.raises(TranscriptNotFound):
        client(error("object_not_found")).get_transcript("x")
    with pytest.raises(FirefliesError) as caught:
        client(error("something_new")).get_transcript("x")
    assert str(caught.value) == "graphql_something_new"
    with pytest.raises(Unauthorized):
        client(lambda _r: httpx.Response(401, text="no")).list_users()
    with pytest.raises(TranscriptNotFound):
        client(lambda _r: data({"transcript": None})).get_transcript("x")


def test_normalizer_is_stable_and_tolerates_missing_parts() -> None:
    fixture = FixtureFirefliesClient.from_directory()
    oac = fixture.get_transcript("FFSYNTH0001")
    assert capture.occurred_at(oac) == datetime(2026, 10, 12, 15, tzinfo=UTC)
    bare = {
        "id": "x",
        "date": 0,
        "sentences": [
            {"text": " "},
            {"text": "a", "start_time": 2, "end_time": 1},
            {"text": "b", "index": 0},
            {"text": "c", "index": 0},
        ],
    }
    assert capture.listed_addresses(bare) == []
    assert capture.segments(bare) == [
        (0, None, None, None, "b"),
        (1, None, None, None, "c"),
        (2, None, 2000, None, "a"),
    ]


def test_meeting_measurements_use_native_metrics_or_timed_speech() -> None:
    from ci_fireflies.analytics import measurements

    def line(sid: int, start: int, end: int) -> dict[str, Any]:
        return {
            "text": "two words",
            "speaker_id": sid,
            "speaker_name": "Sam",
            "start_time": start,
            "end_time": end,
        }

    data = {
        "duration": 7.25,
        "sentences": [line(0, 0, 30), line(1, 35, 45), line(1, 40, 55)],
        "analytics": {
            "speakers": [
                {
                    "speaker_id": 0,
                    "word_count": 60,
                    "duration": 0.5,
                    "duration_pct": 60,
                    "words_per_minute": 120,
                },
                {
                    "speaker_id": 1,
                    "word_count": 30,
                    "duration": 20,
                    "duration_pct": 40,
                    "words_per_minute": 90,
                },
            ]
        },
    }
    meta = measurements(data)
    assert meta["duration_ms"] == 435000
    a, b = meta["meeting_timing"]["speakers"]
    assert (a["speech_ms"], b["speech_ms"]) == (30000, 20000)
    assert (a["share"], b["wpm"], b["estimated"]) == (60, 90, False)
    assert "two words" not in str(meta) and "Sam" not in str(meta)
    del data["analytics"]
    a, b = measurements(data)["meeting_timing"]["speakers"]
    assert (b["share"], b["speech_ms"], b["wpm"], b["estimated"]) == (40, 20000, 12, True)
    bare = measurements({"sentences": [{"text": "Unknown speaker"}]})
    assert bare["duration_ms"] is None
    assert bare["meeting_timing"]["speakers"][0]["wpm"] is None
    assert bare["meeting_timing"]["speakers"][0]["share"] is None


def test_optional_analytics_denial_does_not_block_notes() -> None:
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(json.loads(request.content)["query"])
        if "analytics" in calls[-1]:
            return httpx.Response(200, json={"errors": [{"code": "require_elevated_privilege"}]})
        return data({"transcript": {"id": "only-notes"}})

    assert client(handler).get_transcript("x") == {"id": "only-notes"}
    assert len(calls) == 2 and "words_per_minute" in calls[0] and "analytics" not in calls[1]
