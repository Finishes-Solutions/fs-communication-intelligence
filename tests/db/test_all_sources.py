"""The agent tools across email, Teams, Dialpad and Fireflies: one answer, each reader's
own access applied to every source before anything is listed or counted."""

import json
from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any
from uuid import uuid4

import pytest
from test_conversations import ADMIN, BACK, SAMPLE, company, policy  # noqa: F401
from test_pipeline import MORGAN, NOW, PAT, pipeline  # noqa: F401
from test_risk_only_access import keys, tool

from ci_admin.permissions import save
from ci_conversations.pipeline import Item, Line, ingest
from ci_core.operator import set_risk_fields
from ci_retrieval import conversations, reports, sources
from ci_retrieval.identity import READER_ALL, READER_RISKS, READER_SCOPED, Principal

ALL = [{"source": s, "mode": "all"} for s in ("email", "teams", "dialpad", "fireflies")]
EVERYTHING = Principal(str(uuid4()), "all@example.org", (READER_SCOPED,))
MAIL_ONLY = Principal(str(uuid4()), "mail@example.org", (READER_SCOPED,))
LEGACY = Principal(str(uuid4()), "legacy@example.org", (READER_ALL,))
CHATS = Principal(str(uuid4()), "chats@example.org", (READER_SCOPED,))
RELAY = Principal(str(uuid4()), "relay@example.org", (READER_SCOPED,))
RISKS = Principal(str(uuid4()), "risks@example.org", (READER_RISKS,))
SINCE = {"since": "2026-10-01", "until": "2026-11-30"}
PHONE = "+15551230000"
SAM = {"name": "Sam Carter", "address": "+15559870000"}


def said(native: str, text: str, minutes: int, **changes: Any) -> Item:
    return replace(
        SAMPLE,
        native_id=native,
        occurred=NOW + timedelta(minutes=minutes),
        lines=(Line(text),),
        **changes,
    )


@pytest.fixture(scope="module")
def p(pipeline: dict[str, Any], company: Any) -> dict[str, Any]:  # noqa: F811
    db = company
    teams = {
        "scope": "crew",
        "details": {
            "room": "Site Crew",
            "sender": {"name": "Pat Example", "address": PAT},
            "recipients": [{"name": "Morgan Lee", "address": MORGAN}],
        },
    }
    text = {
        "scope_kind": "dialpad_user",
        "scope": "line",
        "people": (PAT,),
        "details": {"room": "Sam", "sender": SAM, "recipients": [{"address": PHONE}]},
    }
    host = {"sender": {"address": PAT}, "recipients": [{"address": MORGAN}]}
    meeting = {"scope_kind": "fireflies_user", "title": "Owner meeting", "kind": "meeting"}
    with db("ci_ingest") as c:
        for source, item in (
            ("teams", said("t-old", "Please send the drain delay report.", -60, **teams)),
            ("teams", said("t-act", "Please send the signed permit.", 1, **teams)),
            ("teams", said("t-risk", "The inspection delay continues.", 2, **teams)),
            *(("teams", said(f"t-{n}", f"Crew note {n}.", 10 + n, **teams)) for n in range(9)),
            ("dialpad", said("sms:1", "Lien threat from the framer.", 3, **text)),
            (
                "dialpad",
                said(
                    "call:1",
                    "Sam Carter: Please confirm the pour.",
                    4,
                    kind="call",
                    **(text | {"details": text["details"] | {"room": "Sam call"}}),  # type: ignore[operator]
                ),
            ),
            *(
                (
                    "fireflies",
                    said(
                        native,
                        "Talk about the roof.",
                        5,
                        scope=owner,
                        details=host,
                        notes=("Permit delay discussed.",),
                        **meeting,
                    ),
                )
                for native, owner in (("m1", "one"), ("m1", "two"))
            ),
        ):
            ingest(c, BACK, source, "company", item)
        c.commit()
    with db("ci_operator") as c:
        save(c, ADMIN, policy(EVERYTHING, *ALL))
        save(c, ADMIN, policy(MAIL_ONLY, ALL[0]))
        save(c, ADMIN, policy(CHATS, {"source": "teams", "mode": "any", "values": [PAT]}))
        save(c, ADMIN, policy(RELAY, ALL[0], {"source": "teams", "mode": "signals"}))
        save(c, ADMIN, policy(RISKS, ALL[0], {"source": "teams", "mode": "risks"}))
    with db() as c:
        set_risk_fields(c, str(RISKS.upn), ["summary"], "pytest")
        c.commit()
    return pipeline


def by(rows: list[dict[str, Any]]) -> dict[str, int]:
    out: dict[str, int] = {}
    for r in rows:
        out[r["source"]] = out.get(r["source"], 0) + 1
    return out


def ident(p: dict[str, Any], native: str) -> str:
    with p["connect"]() as c:
        return str(
            c.execute("SELECT id FROM communications WHERE native_id=%s", (native,)).fetchone()[
                "id"
            ]
        )


def test_action_items_from_every_source(p: dict[str, Any]) -> None:
    found = tool(p, EVERYTHING, "list_actionable", SINCE | {"limit": 100})
    assert by(found["actions"]).keys() == {"email", "teams", "dialpad"}
    assert by(found["risks"]).keys() == {"email", "teams", "dialpad", "fireflies"}
    dates = [datetime.fromisoformat(r["received_at"]) for r in found["actions"]]
    assert dates == sorted(dates, reverse=True)
    chat = next(r for r in found["actions"] if r["source"] == "teams")
    assert chat["subject"] == "Site Crew" and chat["sender"] == PAT and chat["status"] == "open"
    # Only emails have a page a person can open from an answer.
    assert "view_url" not in chat
    assert all("view_url" in r for r in found["actions"] if r["source"] == "email")
    # History was never classified, so it is not an action item; the answer says so.
    assert ident(p, "t-old") not in {r["communication_id"] for r in found["actions"]}
    assert "search_communications" in found["sources_note"]

    chats = tool(p, EVERYTHING, "list_actionable", SINCE | {"source": "teams"})
    assert by(chats["actions"]) == {"teams": 1} and by(chats["risks"]) == {"teams": 1}
    # Two accounts recorded one meeting: one risk.
    assert by(found["risks"])["fireflies"] == 1
    assert "actions" not in tool(p, EVERYTHING, "list_actionable", {"source": "slack"})
    done = tool(p, EVERYTHING, "list_actionable", SINCE | {"status": "resolved"})
    assert "teams" not in by(done["actions"])


def test_a_persons_items(p: dict[str, Any]) -> None:
    args = SINCE | {"person": MORGAN, "limit": 100}
    named = tool(p, EVERYTHING, "list_actionable", args)
    assert by(named["actions"])["teams"] == 1 and "dialpad" not in by(named["actions"])
    # The sender is not asked by their own message.
    own = tool(p, EVERYTHING, "list_actionable", args | {"person": PAT})
    assert "teams" not in by(own["actions"])
    with p["connect"]() as c:
        c.execute(
            "INSERT INTO action_people(key,display_name,addresses,updated_by)"
            " VALUES('morgan','Morgan',%s,'pytest')",
            ([MORGAN],),
        )
        c.commit()
    try:
        checked = tool(p, EVERYTHING, "list_actionable", args)
        # No per-person check has read the chat, so it is not a confident answer.
        assert "teams" not in by(checked["actions"]) and by(checked["possible"])["teams"] == 1
        stats = tool(
            p,
            EVERYTHING,
            "email_stats",
            SINCE | {"group_by": "source", "dataset": "actions", "person": "morgan"},
        )
        assert stats["possible_not_counted"] == 1
        assert "teams" not in {g["key"] for g in stats["groups"]}
    finally:
        with p["connect"]() as c:
            c.execute("DELETE FROM action_people WHERE key='morgan'")
            c.commit()


@pytest.mark.parametrize("who", [MAIL_ONLY, LEGACY, RELAY])
def test_email_access_alone_shows_no_other_source(p: dict[str, Any], who: Principal) -> None:
    marks = ("Site Crew", "Owner meeting", "Sam Carter", '"teams"', '"dialpad"', '"fireflies"')
    for name, args in (
        ("list_actionable", SINCE),
        ("risk_overview", SINCE),
        ("conversation_risks", SINCE),
        ("email_stats", SINCE | {"group_by": "source"}),
        ("find_files", SINCE),
        ("find_knowledge", {"query": "sam"}),
        ("get_profile", {"name": "Sam Carter"}),
        ("get_thread", {"communication_id": ident(p, "t-act")}),
        ("search_communications", SINCE | {"person": "sam"}),
    ):
        found = tool(p, who, name, args)
        assert not [m for m in marks if m in json.dumps(found)], name
    assert tool(p, who, "list_actionable", SINCE)["actions"]


def test_partial_access_is_applied_before_counting(p: dict[str, Any]) -> None:
    stats = tool(p, CHATS, "email_stats", SINCE | {"group_by": "source"})
    assert [g["key"] for g in stats["groups"]] == ["teams"]
    assert by(tool(p, CHATS, "list_actionable", SINCE)["actions"]) == {"teams": 1}
    assert tool(p, CHATS, "risk_overview", SINCE)["by_source"] == {"teams": 1}
    assert tool(p, CHATS, "get_thread", {"communication_id": ident(p, "sms:1")})["found"] is False


def test_statistics_add_up(p: dict[str, Any]) -> None:
    args = SINCE | {"limit": 200}
    total = {
        g["key"]: g["messages"]
        for g in tool(p, EVERYTHING, "email_stats", args | {"group_by": "source"})["groups"]
    }
    assert total["teams"] == 12 and total["dialpad"] == 2 and total["fireflies"] == 1
    for group in ("day", "week", "month", "sender"):
        groups = tool(p, EVERYTHING, "email_stats", args | {"group_by": group})["groups"]
        split: dict[str, int] = {}
        for g in groups:
            assert g["messages"] == sum(g["by_source"].values())
            for k, n in g["by_source"].items():
                split[k] = split.get(k, 0) + n
        assert split == total, group
    # Email alone is the report it always was.
    with p["connect"]("ci_search") as c:
        before = reports.report_groups(c, EVERYTHING, "messages", "sender")["groups"]
        after = reports.source_groups(c, EVERYTHING, "messages", "sender", source="email")["groups"]
    assert before == [{k: v for k, v in g.items() if k != "by_source"} for g in after]
    risk = tool(p, EVERYTHING, "email_stats", args | {"group_by": "source", "dataset": "risks"})
    assert {g["key"]: g["risks"] for g in risk["groups"]}["dialpad"] == 1
    mail = tool(p, EVERYTHING, "email_stats", args | {"group_by": "mailbox"})
    assert all(g["by_source"].keys() == {"email"} for g in mail["groups"])


def test_risk_reports(p: dict[str, Any]) -> None:
    every = tool(p, EVERYTHING, "risk_overview", SINCE | {"item_limit": 100})
    mail = tool(p, EVERYTHING, "risk_overview", SINCE | {"source": "email"})
    assert every["by_source"] == {
        "email": mail["total"], "teams": 1, "dialpad": 1, "fireflies": 1,
    }  # fmt: skip
    assert every["total"] == sum(every["by_source"].values()) == len(every["items"])
    assert every["matrix"]["unrated"] == mail["matrix"]["unrated"] + 3
    assert sum(s["risks"] for s in every["series"]) == every["total"]
    # The console's Risk page keeps its email answer.
    with p["connect"]("ci_search") as c:
        page = reports.risk_overview(c, EVERYTHING, since=NOW - timedelta(days=20), until=None)
    assert "by_source" not in page and all("source" not in i for i in page["items"])

    listed = tool(p, EVERYTHING, "conversation_risks", SINCE)
    assert listed["by_source"] == every["by_source"]
    # This reader may open every one of them, so no chosen fields are needed.
    assert len(listed["items"]) == every["total"] and "fields_shown" not in listed
    assert all(i["communication_id"] and i["risk_ai"] for i in listed["items"])
    one = tool(p, EVERYTHING, "conversation_risks", SINCE | {"source": "dialpad"})
    assert one["by_source"] == {"dialpad": 1}
    assert tool(p, EVERYTHING, "conversation_risks", {"until": "2026-01-02", "days": 1})


def test_risk_only_reader_gets_chosen_fields_only(p: dict[str, Any]) -> None:
    for name in ("risk_overview", "conversation_risks", "list_actionable"):
        found = tool(p, RISKS, name, SINCE)
        items = found.get("risks") or found.get("items")
        assert items and (name == "list_actionable" or found["by_source"]["teams"] == 1), name
        assert all(i.keys() <= {"source", "risk_ai"} for i in items), name
        assert not keys(found) & {"communication_id", "view_url", "teams_link", "mailbox"}
        assert "Site Crew" not in json.dumps(found) and "Sam Carter" not in json.dumps(found)
    assert "error" in tool(p, RISKS, "get_thread", {"communication_id": ident(p, "t-risk")})
    assert "error" in tool(p, RISKS, "find_files", SINCE)


def test_search_by_dates_and_person(p: dict[str, Any]) -> None:
    def ids(**args: Any) -> set[str]:
        found = tool(p, EVERYTHING, "search_communications", {"limit": 25} | args)
        return {r["communication_id"] for r in found["results"]}

    old = ident(p, "t-old")
    # Activation is 2026-10-28 00:00 UTC, 7 PM the evening before in Texas.
    assert old in ids(source="teams", until="2026-10-27T19:00")
    assert old not in ids(source="teams", since="2026-10-27T19:00")
    assert len(ids(since="2026-10-27T19:03", until="2026-10-27T19:05")) == 2
    assert ids(person="sam carter") == {ident(p, "sms:1"), ident(p, "call:1")}
    assert ids(person="987000", kind="call") == {ident(p, "call:1")}
    assert not ids(person="100%")
    assert "error" in tool(p, EVERYTHING, "search_communications", {"source": "email"})
    assert "error" in tool(p, EVERYTHING, "search_communications", {"since": "yesterday"})


def test_read_a_whole_chat(p: dict[str, Any]) -> None:
    def read(native: str, **args: Any) -> dict[str, Any]:
        return tool(p, EVERYTHING, "get_thread", {"communication_id": ident(p, native)} | args)

    whole = read("t-0")
    assert [m["text"] for m in whole["messages"]][:2] == [
        "Please send the drain delay report.",
        "Please send the signed permit.",
    ]
    order = [m["communication_id"] for m in whole["messages"]]
    assert len(order) == 12 and not whole["more_before"] and not whole["more_after"]
    # Page out from the middle, in both directions, without a gap or a repeat.
    seen = [m["communication_id"] for m in read("t-3", limit=3)["messages"]]
    assert len(seen) == 3 and ident(p, "t-3") == seen[1]
    for direction in ("before", "after"):
        while True:
            edge = seen[0] if direction == "before" else seen[-1]
            more = tool(
                p,
                EVERYTHING,
                "get_thread",
                {"communication_id": edge, "direction": direction, "limit": 2},
            )
            new = [m["communication_id"] for m in more["messages"]]
            assert len(new) <= 2
            seen = new + seen if direction == "before" else seen + new
            if not more["more_" + direction]:
                break
    assert seen == order
    assert "error" in read("t-0", direction="sideways")


def test_read_a_call_a_meeting_and_an_email(p: dict[str, Any]) -> None:
    call = tool(p, EVERYTHING, "get_thread", {"communication_id": ident(p, "call:1")})
    assert call["source"] == "dialpad" and "confirm the pour" in call["segments"][0]["text"]
    assert call["people"][0] == SAM
    meeting = tool(p, EVERYTHING, "get_thread", {"communication_id": ident(p, "m1")})
    assert meeting["subject"] == "Owner meeting" and "Permit delay" in meeting["summary_notes"]
    assert "roof" in meeting["segments"][0]["text"]
    past = tool(p, EVERYTHING, "get_thread", {"communication_id": ident(p, "m1"), "offset": 50})
    assert past["segments"] == [] and "summary_notes" not in past
    mail = tool(p, EVERYTHING, "list_email", SINCE | {"limit": 1})["results"][0]["communication_id"]
    thread = tool(p, EVERYTHING, "get_thread", {"communication_id": mail})
    assert thread["messages"] and thread["communication_id"] == mail and "source" not in thread


def test_a_long_chat_is_cut_at_the_far_end() -> None:
    from ci_retrieval.mcp_server import MAX_RESPONSE_CHARS, _fit_thread, _size

    def chat() -> dict[str, Any]:
        rows = [{"communication_id": str(n), "text": "x" * 1000} for n in range(60)]
        return {"messages": rows, "more_before": False, "more_after": False}

    for anchor, direction, first, last in (
        ("30", "around", True, True), ("x", "before", True, False), ("x", "after", False, True),
    ):  # fmt: skip
        cut = _fit_thread(chat(), anchor, direction)
        assert _size(cut) <= MAX_RESPONSE_CHARS and len(cut["messages"]) > 15
        assert (cut["more_before"], cut["more_after"]) == (first, last)
        ids = [m["communication_id"] for m in cut["messages"]]
        assert anchor == "x" or anchor in ids


def test_files_from_every_source(p: dict[str, Any], tmp_path: Any) -> None:
    import httpx

    from ci_conversations import files as copies
    from ci_conversations.pipeline import source
    from ci_processing.originals import DirectoryStore

    with p["connect"]("ci_ingest") as c, httpx.Client() as http:
        sent = {
            "scope": "plans",
            "details": {"files": ["Site Plan.pdf"], "sender": {"name": "Pat", "address": PAT}},
        }
        for n in range(2):
            ingest(c, BACK, "teams", "company", said(f"f{n}", "See file.", 40 + n, **sent))
        cid = source(c, "dialpad", "company")["connection_id"]
        copies.capture(c, DirectoryStore(tmp_path), cid, http)
        c.commit()

    def names(**args: Any) -> list[tuple[str, str]]:
        found = tool(p, EVERYTHING, "find_files", SINCE | {"limit": 50} | args)["files"]
        return [(f["source"], f["name"]) for f in found]

    every = names()
    assert {s for s, _ in every} == {"email", "teams", "dialpad"}
    assert ("teams", "Site Plan.pdf") in names(query="site plan")
    assert names(source="teams", file_type="dwg") == []
    assert {s for s, _ in names(sender="pat", source="teams")} == {"teams"}
    # File text is indexed for email only; mailboxes hold email only.
    assert {s for s, _ in names(query="plan", search_in="text")} <= {"email"}
    assert {s for s, _ in names(mailbox="finishes")} == {"email"}
    # Pages follow one another without a gap.
    paged: list[tuple[str, str]] = []
    more = True
    while more:
        page = tool(p, EVERYTHING, "find_files", SINCE | {"limit": 2, "offset": len(paged)})
        paged += [(f["source"], f["name"]) for f in page["files"]]
        more = page["has_more"]
    assert paged == every
    stored = tool(p, EVERYTHING, "find_files", SINCE | {"source": "dialpad"})["files"][0]
    assert stored["file_id"] and stored["stored"] and "download_url" not in stored
    assert {s for s, _ in names(source="email")} == {"email"}


def test_long_file_periods_read_the_newest_part_first(p: dict[str, Any], monkeypatch: Any) -> None:
    from ci_retrieval import files

    args = {"since": "2024-01-01", "until": "2027-06-01", "source": "email", "limit": 50}
    whole = tool(p, EVERYTHING, "find_files", args)
    with p["connect"]("ci_search") as c:
        once = files.list_files(c, EVERYTHING, limit=100)["files"]
    assert [(f["file_key"], f["emails"]) for f in whole["files"]] == [
        (f["file_key"], f["emails"]) for f in once
    ]
    assert not whole["has_more"] and "email_note" not in whole
    monkeypatch.setattr(files, "READ_SECONDS", -1.0)
    cut = tool(p, EVERYTHING, "find_files", args)
    assert cut["files"] == [] and cut["has_more"]
    assert cut["email_searched_since"].startswith("2027-05")
    rest = tool(p, EVERYTHING, "find_files", args | {"until": "2026-10-31"})
    assert rest["files"]


def test_knowledge_and_profiles(p: dict[str, Any]) -> None:
    found = tool(p, EVERYTHING, "find_knowledge", {"query": "sam car"})
    person = found["conversation_results"][0]
    assert (person["kind"], person["name"], person["address"]) == (
        "person", "Sam Carter", SAM["address"],
    )  # fmt: skip
    assert person["records"] == 2 and person["sources"] == ["dialpad"]
    assert tool(p, EVERYTHING, "find_knowledge", {"query": "owner", "kind": "meeting"})[
        "conversation_results"
    ][0]["records"] == 1  # fmt: skip
    mail = tool(p, EVERYTHING, "find_knowledge", {"query": "sam car", "source": "email"})
    assert "conversation_results" not in mail and mail["results"] == found["results"]

    sam = tool(p, EVERYTHING, "get_profile", {"name": "Sam Carter"})
    assert sam["entity"] is None
    seen = sam["conversation_activity"]
    assert (seen["records"], seen["named"], seen["by_source"]) == (2, 2, {"dialpad": 2})
    assert (seen["risks"], seen["actions"]) == (1, 1)
    # Words in the text count apart from names, and reach the unclassified history.
    drain = tool(p, EVERYTHING, "get_profile", {"name": "drain delay report"})
    assert drain["conversation_activity"]["mentioned"] == 1
    assert drain["conversation_activity"]["recent"][0]["communication_id"] == ident(p, "t-old")
    assert tool(p, EVERYTHING, "get_profile", {"name": "Nobody Atall"})["found"] is False
    pat = tool(p, EVERYTHING, "find_knowledge", {"kind": "person"})["results"][0]
    both = tool(p, EVERYTHING, "get_profile", {"entity_id": pat["entity_id"]})
    assert both["entity"]["entity_id"] == pat["entity_id"] and "facts" in both


def test_tool_limits_apply_per_source(p: dict[str, Any]) -> None:
    """An MCP limit on one tool narrows that tool's sources and no other's."""
    with p["connect"]("ci_operator") as c:
        save(
            c,
            ADMIN,
            policy(EVERYTHING, {"source": "teams", "mode": "all"})
            | {"channel": "mcp", "tools": ["list_actionable", "email_stats"]},
        )
        c.commit()
    try:
        found = tool(p, EVERYTHING, "list_actionable", SINCE)
        assert by(found["actions"]) == {"teams": 1} and by(found["risks"]) == {"teams": 1}
        stats = tool(p, EVERYTHING, "email_stats", SINCE | {"group_by": "source"})
        assert [g["key"] for g in stats["groups"]] == ["teams"]
        assert tool(p, EVERYTHING, "find_files", SINCE)["error"] == "mcp_access_denied"
    finally:
        with p["connect"]() as c:
            c.execute("DELETE FROM mcp_policies")
            c.execute("DELETE FROM managed_mcp_readers")
            c.commit()


def test_calls_are_recorded_with_their_sources(p: dict[str, Any]) -> None:
    tool(p, EVERYTHING, "list_actionable", SINCE | {"source": "dialpad"})
    with p["connect"]() as c:
        row = c.execute(
            "SELECT details FROM audit_events WHERE action='list_actionable'"
            " ORDER BY occurred_at DESC LIMIT 1"
        ).fetchone()
    assert row["details"]["providers"] == ["dialpad"]
    assert "Lien threat" not in json.dumps(row["details"])


def test_unknown_source_is_refused(p: dict[str, Any]) -> None:
    with pytest.raises(ValueError, match="source must be"):
        sources.check("sms")
    with p["connect"]("ci_search") as c:
        assert conversations.thread(c, EVERYTHING, "not-an-id") is None
