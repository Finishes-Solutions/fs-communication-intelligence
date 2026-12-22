import hmac
import json
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import jwt
import pytest

from ci_conversations import providers as p
from ci_conversations.evidence import facts
from ci_fireflies.fixture import FixtureFirefliesClient
from ci_processing.classification import ClassificationInput, FakeClassifier

WHEN = datetime(2026, 10, 12, 15, tzinfo=UTC)
END = WHEN + timedelta(days=1)
MS = int(WHEN.timestamp() * 1000)
KEY = "synthetic-fixture-key-material-abbc1234"
PARTIES = {"target": {"id": 501, "email": "alex@a.test"}, "contact": {"email": "sam@b.test"}}


def test_graph_company_paging_duplicate_chats_replies_and_visible_history() -> None:
    def mock(req: httpx.Request) -> httpx.Response:
        path = req.url.path
        expected = "directory" if path.endswith(("/users", "/users-next")) else "fixture"
        assert req.headers["Authorization"] == "Bearer " + expected
        result: dict[str, Any]
        row = {
            "id": "r1",
            "createdDateTime": WHEN.isoformat(),
            "body": {"contentType": "html", "content": "<p>Install <b>drain</b></p>"},
            "from": {"user": {"id": "u1"}},
        }
        if path.endswith("/users"):
            result = {
                "value": [{"id": "u1", "mail": "pat@example.org"}],
                "@odata.nextLink": p.GRAPH + "users-next",
            }
        elif path.endswith("/users-next"):
            result = {"value": [{"id": "u2", "mail": "jo@example.org"}]}
        elif path.endswith("/teams"):
            result = {"value": [{"id": "t"}]}
        elif path.endswith("/channels"):
            result = {"value": [{"id": "standard", "displayName": "General"}]}
        elif path.endswith(("/group", "/pair", "/meeting")):
            result = {"chatType": "group", "topic": "West project"}
        elif path.endswith("/members"):
            result = {
                "value": [
                    {"userId": "u1", "visibleHistoryStartDateTime": WHEN.isoformat()},
                    {"userId": "u2", "visibleHistoryStartDateTime": END.isoformat()},
                ]
            }
        elif "channels/" in path:
            result = {
                "value": [
                    {**row, "replyToId": "p1", "channelIdentity": {"teamId": "t", "channelId": k}}
                    for k in ["standard", "private", "shared"]
                ]
            }
        else:
            assert "$filter" in req.url.params
            result = {"value": [{**row, "chatId": chat} for chat in ["pair", "group", "meeting"]]}
        return httpx.Response(200, json=result)

    with httpx.Client(transport=httpx.MockTransport(mock)) as client:
        rows = list(
            p.teams(client, lambda: "fixture", WHEN, END, directory_token=lambda: "directory")
        )
    assert len(rows) == len({r.native_id for r in rows}) == 6
    assert all(r.people == ("pat@example.org",) and not r.complete for r in rows)
    assert rows[0].native_id == "t/standard/p1/r1"
    assert rows[0].details["room"] == "General"
    assert rows[0].details["reply"] and "parentMessageId=p1" in rows[0].details["link"]
    assert rows[-1].details["room"] == "West project"
    assert not rows[-1].details["recipients"]  # joined after the message
    assert all(r.lines[0].text.strip() == "Install drain" for r in rows)


def test_graph_throttled_export_retries_before_completing(monkeypatch: pytest.MonkeyPatch) -> None:
    waits: list[int] = []
    monkeypatch.setattr("ci_conversations.providers.time.sleep", waits.append)
    marks: dict[str, str | None] = {}

    def mock(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("/users"):
            return httpx.Response(200, json={"value": [{"id": "a"}, {"id": "b"}]})
        assert "/users/a/" not in req.url.path
        if "/users/b/" in req.url.path and not waits:
            assert not marks
            return httpx.Response(429, headers={"Retry-After": "5"})
        return httpx.Response(200, json={"value": []})

    with httpx.Client(transport=httpx.MockTransport(mock)) as client:
        assert not list(
            p.teams(
                client,
                lambda: "token",
                WHEN,
                END,
                resume={"users/a/chats/getAllMessages": END},
                mark=marks.__setitem__,
            )
        )
    assert waits == [5]
    assert marks == {"users/b/chats/getAllMessages": None}


def test_graph_foreign_next_link_fails_before_sending_credentials() -> None:
    def mock(req: httpx.Request) -> httpx.Response:
        assert req.url.host == "graph.microsoft.com"
        return httpx.Response(200, json={"value": [], "@odata.nextLink": "https://other.example/"})

    with (
        httpx.Client(transport=httpx.MockTransport(mock)) as client,
        pytest.raises(ValueError, match="Graph"),
    ):
        list(p.teams(client, lambda: "fixture", WHEN, END))


def test_signed_sms_and_frozen_export_time() -> None:
    data = {
        **PARTIES,
        "id": 57,
        "created_date": MS,
        "event_timestamp": MS + 2000,
        "text_content": "Install extra conduit",
        "mms_url": "https://example.org/private",
    }
    raw = jwt.encode(data, KEY, algorithm="HS256").encode()
    event = p.sms_event(raw, KEY)
    assert event.occurred == WHEN and event.lines[0].text == "Install extra conduit"
    assert p.dialpad_item(data, history=True).historical
    with pytest.raises(jwt.InvalidTokenError):
        p.sms_event(raw, KEY + "bad")


def test_call_export_and_missing_transcript() -> None:
    def mock(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("/call"):
            if req.url.params.get("cursor"):
                return httpx.Response(
                    200, json={"items": [{**PARTIES, "date_started": MS, "call_id": 8}]}
                )
            return httpx.Response(
                200,
                json={"items": [{**PARTIES, "date_started": MS, "call_id": 7}], "cursor": "next"},
            )
        if req.url.path.endswith("/8"):
            return httpx.Response(404)
        return httpx.Response(
            200,
            json={
                "lines": [
                    {"type": "moment", "content": "AI note"},
                    {
                        "type": "transcript",
                        "time": (WHEN + timedelta(seconds=3)).isoformat(),
                        "name": "Sam",
                        "content": "Extra work",
                    },
                ]
            },
        )

    with httpx.Client(transport=httpx.MockTransport(mock)) as client:
        first, second = p.calls(client, "fixture", WHEN, END)
    assert len(first.lines) == 1 and first.lines[0].start_ms == 3000 and not second.lines


def test_fireflies_webhook_and_company_transcript() -> None:
    raw = json.dumps({"event": "meeting.transcribed", "meeting_id": "FFSYNTH0001"}).encode()
    sig = "sha256=" + hmac.digest(KEY.encode(), raw, "sha256").hex()
    assert p.meeting_event(raw, sig, KEY) == "FFSYNTH0001"
    with pytest.raises(ValueError, match="signature"):
        p.meeting_event(raw + b" ", sig, KEY)
    rows = list(p.meetings(FixtureFirefliesClient.from_directory(), WHEN, END))
    assert rows and rows[0].occurred == WHEN and rows[0].lines[0].speaker


@pytest.mark.parametrize(
    "text",
    [
        "Do not install extra drains",
        "Training example: install extra drains",
        "Should we install the second drain?",
        "“Install extra drains”",
        "$140,000",
        "They told them to install a second drain",
    ],
)
def test_only_directives_can_raise(text: str) -> None:
    signal = facts(["AQ-123", text], FakeClassifier().classify(ClassificationInput("AQ-123", text)))
    assert not signal or signal["kind"] != "direction"


def test_feed_contains_no_transcript_mail_or_figures() -> None:
    text = "Install the second drain today. $140,000. Owner signature later."
    event = facts(["AQ-123", text], FakeClassifier().classify(ClassificationInput("AQ-123", text)))
    assert event == {
        "schema": 2,
        "kind": "direction",
        "proof": None,
        "risk": None,
        "topics": ["drain"],
        "order": None,
        "hints": ["AQ-123"],
        "seq": 0,
        "ambiguous": False,
    }


def test_teams_inaccessible_partition_does_not_skip_other_users() -> None:
    marks: dict[str, str | None] = {}

    def mock(req: httpx.Request) -> httpx.Response:
        path = req.url.path
        if path.endswith("/users"):
            return httpx.Response(200, json={"value": [{"id": "a"}, {"id": "b"}]})
        if "/users/a/" in path:
            return httpx.Response(403)
        return httpx.Response(200, json={"value": []})

    with (
        httpx.Client(transport=httpx.MockTransport(mock)) as client,
        pytest.raises(RuntimeError, match="incomplete"),
    ):
        list(p.teams(client, lambda: "fixture", WHEN, END, mark=marks.__setitem__))
    assert marks == {"users/a/chats/getAllMessages": "403", "users/b/chats/getAllMessages": None}


def test_existing_fireflies_notes_without_an_ai_chat_backend() -> None:
    from ci_conversations.sync import meeting_backends
    from ci_core.settings import Settings
    from ci_fireflies.capture import notes

    cfg = Settings(deployment_environment="local")
    assert not hasattr(meeting_backends(cfg), "classifier")
    record = {
        "summary": {
            "overview": "Already summarized",
            "short_summary": "Already summarized",
            "keywords": ["Roof", "Permit", "Roof"],
            "action_items": "Call the city",
        }
    }
    assert notes(record) == (
        "Overview\nAlready summarized",
        "Action items\nCall the city",
        "Keywords\nPermit, Roof",
    )
    rows = list(p.meetings(FixtureFirefliesClient.from_directory(), WHEN, END))
    assert any("Action items" in note for note in rows[0].notes)


def test_teams_explicit_files_ignore_pasted_urls_and_unfurls() -> None:
    row = {
        "chatId": "19:chat",
        "id": "123",
        "createdDateTime": WHEN.isoformat(),
        "from": {"user": {"id": "a", "displayName": "Alex"}},
        "body": {"contentType": "html", "content": '<attachment id="exam"></attachment>'},
        "attachments": [
            {
                "id": "exam",
                "contentType": "reference",
                "name": "Costs.xlsx",
                "contentUrl": "https://tenant.sharepoint.com/file?secret=123",
            },
            {"contentType": "application/vnd.microsoft.card.thumbnail", "name": "Other.pdf"},
        ],
    }
    roster = [
        {"userId": "b", "displayName": "Blake", "visibleHistoryStartDateTime": WHEN.isoformat()}
    ]
    item = p.team_message(row, roster, {"a": "alex@test.org", "b": "blake@test.org"})
    assert item.details["files"] == ["Costs.xlsx"] and item.details["file_only"]
    assert item.details["sender"]["name"] == "Alex"
    assert item.details["recipients"] == [{"name": "Blake", "address": "blake@test.org"}]
    assert "sharepoint" not in str(item)
    for before, after in [("", ""), ("Before ", " after")]:
        content = before + '<attachment id="exam"><p>Document preview</p></attachment>' + after
        parsed = p.team_message(
            {**row, "body": {"contentType": "html", "content": content}}, roster, {}
        )
        assert parsed.details["files"] == ["Costs.xlsx"]
        assert parsed.details["file_only"] == (not before)
        assert parsed.lines[0].text == (before + after if before else "Shared files: Costs.xlsx")
    assert item.details["link"].startswith("https://teams.microsoft.com/l/message/")
    pasted = p.team_message(
        {**row, "attachments": [], "body": {"content": "https://example.sharepoint.com/test.pdf"}},
        [],
        {},
    )
    assert not pasted.details["files"]


def test_unavailable_roster_does_not_skip_other_chats_in_same_export() -> None:
    marks: dict[str, str | None] = {}
    got: list[Any] = []

    def mock(req: httpx.Request) -> httpx.Response:
        path = req.url.path
        if path.endswith("/users"):
            return httpx.Response(200, json={"value": [{"id": "u"}]})
        if path.endswith("/teams"):
            return httpx.Response(200, json={"value": []})
        if path.endswith("getAllMessages"):
            return httpx.Response(
                200,
                json={
                    "value": [
                        {
                            "id": str(i),
                            "createdDateTime": WHEN.isoformat(),
                            "chatId": chat,
                            "body": {"content": "ok"},
                        }
                        for i, chat in enumerate(["closed", "open", "closed"])
                    ]
                },
            )
        if "closed" in path:
            return httpx.Response(403)
        return httpx.Response(200, json={"value": [{"userId": "u"}]})

    with httpx.Client(transport=httpx.MockTransport(mock)) as client, pytest.raises(RuntimeError):
        got.extend(p.teams(client, lambda: "fixture", WHEN, END, mark=marks.__setitem__))
    assert [message.scope for message in got] == ["open"]
    assert marks == {"users/u/chats/getAllMessages": "roster_403"}


def test_dialpad_naive_transcript_utc_and_strict_event_timestamp() -> None:
    line = {"time": "2026-12-21T22:01:40.895718", "content": "Extra work"}
    call = {**PARTIES, "date_started": "2026-12-21T22:01:14.486Z", "call_id": 7}
    assert p.dialpad_item(call, [line]).lines[0].start_ms == 26410
    with pytest.raises(ValueError, match="time zone"):
        p.dialpad_item({**call, "date_started": line["time"]}, [line])


def test_dialpad_empty_transcript_and_rate_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    waits: list[float] = []
    monkeypatch.setattr("ci_conversations.providers.time.sleep", waits.append)

    def mock(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("/call"):
            return httpx.Response(
                200, json={"items": [{**PARTIES, "date_started": MS, "call_id": 8}]}
            )
        if not waits:
            return httpx.Response(429, headers={"Retry-After": "2"})
        return httpx.Response(200, json={"call_id": 8})

    with httpx.Client(transport=httpx.MockTransport(mock)) as http:
        (item,) = p.calls(http, "fixture", WHEN, END)
    assert waits == [2] and not item.lines


def test_sms_export_content_and_private_redirect() -> None:
    from ci_conversations.sms import download, parse_report

    content = (
        b"date,timezone,message_id,target_id,target_type,email,encrypted_aes_text,mms\n"
        b"2026-10-12 15:00:00,UTC,55,1,user,alex@a.test,Extra work,https://private.test\n"
        b"2026-10-13 15:00:00,UTC,56,1,user,alex@a.test,Too late,\n"
    )

    def mock(req: httpx.Request) -> httpx.Response:
        if req.url.host == "blobs.dialpad.com":
            assert "Authorization" not in req.headers
            return httpx.Response(200, content=content)
        if req.url.path == "/download":
            return httpx.Response(302, headers={"location": "https://blobs.dialpad.com/export"})
        return httpx.Response(
            200, json={"status": "complete", "download_url": "https://dialpad.com/download"}
        )

    with httpx.Client(transport=httpx.MockTransport(mock)) as http:
        assert download(http, "fixture", "00000000-0000-0000-0000-000000000001") == content
    (item,) = parse_report(content, WHEN, END)
    assert item.historical and item.lines[0].text == "Extra work" and not item.complete
    assert "private.test" not in str(item) and item.native_id == "sms:55"
    assert item.native_id == p.dialpad_item({"created_date": MS, "id": 55, **PARTIES}).native_id
    with pytest.raises(ValueError, match="UTC"):
        parse_report(content.replace(b"UTC", b"CST"), WHEN, END)


def test_dialpad_transferred_call_uses_only_original_scope() -> None:
    visited = []

    def mock(req: httpx.Request) -> httpx.Response:
        visited.append(req.url.path)
        if req.url.path.endswith("/call"):
            if req.url.params.get("cursor"):
                return httpx.Response(200, json={})
            return httpx.Response(
                200,
                json={
                    "cursor": "last",
                    "items": [
                        {**PARTIES, "date_started": MS, "call_id": 7},
                        {
                            **PARTIES,
                            "date_started": MS,
                            "call_id": 8,
                            "entry_point_call_id": 7,
                            "target": {"id": 777},
                        },
                        {**PARTIES, "date_started": MS, "call_id": 9},
                    ],
                },
            )
        return httpx.Response(200, json={"call_id": "7", "lines": [{"content": "Work"}]})

    with httpx.Client(transport=httpx.MockTransport(mock)) as http:
        (original,) = p.calls(http, "fixture", WHEN, END, settled={"9"})
    assert original.scope == "501" and original.native_id == "call:7"
    assert not any(v.endswith("/9") for v in visited)


def test_phone_names_match_both_sides_without_guessing_shared_numbers() -> None:
    from ci_conversations.names import directory, enrich

    def mock(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("contacts"):
            assert req.url.params["include_local"] == "false"
            return httpx.Response(
                200,
                json={
                    "items": [
                        {"display_name": "Vendor", "phones": ["555-111-2222"]},
                        {"display_name": "Former owner", "phones": ["555-333-0000"]},
                    ]
                },
            )
        return httpx.Response(
            200,
            json={
                "items": [
                    {
                        "display_name": "Team member",
                        "phone_numbers": ["+15551110000", "+15553330000"],
                    }
                ]
            },
        )

    with httpx.Client(transport=httpx.MockTransport(mock)) as client:
        labels = directory(client, "fixture")
    assert "15553330000" not in labels
    event = p.dialpad_item(
        {
            "id": "001",
            "created_date": MS,
            "from_number": "+15551110000",
            "to_numbers": ["['+15551112222']"],
            "text_content": "Test",
        }
    )
    result = enrich(event.details, labels)
    assert result["sender"]["name"] == "Team member"
    assert result["recipients"] == [{"name": "Vendor", "address": "+15551112222"}]
    call = {
        "date_started": MS,
        "call_id": "42",
        "target": {"name": "John"},
        "contact": {"name": "Sam"},
        "external_number": "+15551112222",
        "internal_number": "+15551110000",
    }
    for direction, start, end in [("inbound", "Sam", "John"), ("outbound", "John", "Sam")]:
        row = p.dialpad_item({**call, "direction": direction}, [])
        assert row.details["sender"]["name"] == start
        assert row.details["recipients"][0]["name"] == end


@pytest.mark.parametrize(
    "text",
    [
        "R-9 is resolved?",
        "R-9 is not resolved.",
        "I think R-9 is resolved.",
        "If R-9 is resolved, pay them.",
        "R-9 is resolved. Correction, it is still open.",
        "BW-200 R-9 is resolved.",
        "R-9 is resolved. R-10 has been resolved.",
        "R-9 is resolved only in the example.",
        "R-9 is resolved. The roof is delayed.",
        "R-9 is resolved in the simulation.",
        "CO-77 was approved. CO-78 was signed.",
        "R-9 is resolved. We reopened it.",
        "R-9 is resolved. Ignore that.",
    ],
)
def test_conflicting_or_weak_evidence_cannot_close(text: str) -> None:
    event = facts(["AQ-123", text], FakeClassifier().classify(ClassificationInput("AQ-123", text)))
    assert event and event["kind"] not in {"resolution", "direction"} and event["proof"] is None


def test_only_live_source_words_establish_resolution() -> None:
    msg = "AQ-123 R-009 has been resolved."
    answer = FakeClassifier().classify(ClassificationInput("Standup", msg))
    event = facts(["Standup", msg], answer, speech=1)
    assert event and event["risk"] == "9" and event["proof"] == "resolved"
    assert event["kind"] == "resolution" and event["hints"] == ["AQ-123"]
    assert msg not in str(event)
    recap = facts(["Standup", "Discussed the roof.", msg], answer, speech=1)
    assert recap and recap["proof"] is None
    signed = facts(["AQ-123", "Change order #0007 was approved."], answer)
    assert signed and signed["proof"] == "approved" and signed["order"] == "7"
    no_code = facts(["Standup", "R-9 has been resolved."], answer)
    assert no_code and not no_code["proof"]


def test_text_export_skips_only_rows_without_a_line() -> None:
    from ci_conversations.sms import parse_report

    head = "message_id,date,timezone,target_id,target_type,encrypted_aes_text,from_phone,to_phone\n"
    at = WHEN.replace(tzinfo=None).isoformat(sep=" ")
    good = f"1,{at},UTC,9,user,Pipe is in,7135550100,7135550101\n"
    orphan = f"2,{at},UTC,,,Pipe is in,7135550100,7135550101\n"
    assert [i.native_id for i in parse_report((head + good + orphan).encode(), WHEN, END)] == [
        "sms:1"
    ]
    with pytest.raises(ValueError, match="line identity"):
        parse_report((head + orphan).encode(), WHEN, END)


def test_department_line_is_kept_when_a_person_answers() -> None:
    marketing = {"id": 9, "type": "department", "name": "Marketing"}
    person = {"id": 501, "type": "user", "name": "Alex", "email": "alex@a.test"}
    call = {"date_started": MS, "call_id": 7, "target": person, "direction": "inbound"}
    routed = p.dialpad_item({**call, "entry_point_target": marketing}, [])
    assert routed.details["department"] == "Marketing"
    assert routed.scope == "501" and routed.people == p.dialpad_item(call, []).people
    assert "department" not in p.dialpad_item(call, []).details
    assert "department" not in p.dialpad_item({**call, "entry_point_target": person}, []).details
    text = {"id": 8, "created_date": MS, "target": marketing, "text_content": "Banner is ready"}
    assert p.dialpad_item(text).details["department"] == "Marketing"
