"""Staff photos: refreshed from a fake Graph, looked up by address, never beyond it."""

import base64
from typing import Any

import httpx
import pytest
from test_pipeline import pipeline  # noqa: F401

from ci_conversations import photos

JPG = b"\xff\xd8\xff" + b"synthetic"
PNG = b"\x89PNG\r\n\x1a\n" + b"synthetic"


def graph(state: dict[str, Any]) -> httpx.Client:
    def answer(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if "dialpad.com" in request.url.host:
            return httpx.Response(200, json={"items": state["dialpad"]})
        if path.endswith("/users"):
            if "skip" in request.url.params:
                return httpx.Response(200, json={"value": state["users"][1:]})
            return httpx.Response(
                200,
                json={
                    "value": state["users"][:1],
                    "@odata.nextLink": photos.GRAPH + "users?skip=1",
                },
            )
        user = path.split("/users/")[1].split("/")[0]
        reply = state["photos"].get(user, {}).get("small" if "/photos/" in path else "any")
        if isinstance(reply, int):
            return httpx.Response(reply, headers={"Retry-After": "0"})
        return httpx.Response(200, content=reply) if reply else httpx.Response(404)

    return httpx.Client(transport=httpx.MockTransport(answer))


def user(uid: str, mail: str, *aliases: str) -> dict[str, Any]:
    return {"id": uid, "mail": mail, "userPrincipalName": mail, "proxyAddresses": list(aliases)}


def test_refresh_and_lookup(pipeline: dict[str, Any]) -> None:  # noqa: F811
    state: dict[str, Any] = {
        "users": [
            user("u1", "Ana@fixture.test", "SMTP:ana@fixture.test", "smtp:a.lee@fixture.test"),
            user("u2", "ben@fixture.test"),
            user("u3", "cam@fixture.test"),
            user("u4", "dee@fixture.test"),
        ],
        "photos": {
            "u1": {"small": JPG},
            "u2": {"any": PNG},  # no small size: the default one is used
            "u4": {"small": b"<svg onload=x>"},  # not a photo type the page shows
        },
        "dialpad": [
            {"emails": ["ana@fixture.test"], "phone_numbers": ["+15550100001", "+15550100009"]},
            {"emails": ["ben@fixture.test"], "phone_numbers": ["+15550100009"]},
        ],
    }

    def look(addresses: list[str]) -> dict[str, str]:
        with pipeline["connect"]("ci_search") as reader:
            return photos.lookup(reader, addresses)

    with graph(state) as http, pipeline["connect"]("ci_ingest") as conn:
        assert photos.due(conn)
        counts = photos.refresh(conn, http, lambda: "token", "key")
        assert counts == {"people": 4, "photos": 2, "failed": 0}
        assert not photos.due(conn)
        found = look(
            [
                "A.Lee@fixture.test",
                "ben@fixture.test",
                "cam@fixture.test",
                "dee@fixture.test",
                "+1 555 010 0001",
                "+15550100009",
                "outsider@elsewhere.test",
                "",
            ],
        )
        # A number two people share, people without a photo and outsiders have none.
        assert set(found) == {"A.Lee@fixture.test", "ben@fixture.test", "+1 555 010 0001"}
        assert found["ben@fixture.test"] == "data:image/png;base64," + base64.b64encode(PNG).decode(
            "ascii"
        )

        # A failed read keeps the earlier copy, a removed photo and a removed person go.
        state["photos"] = {"u1": {"small": 500}}
        state["users"].pop()
        assert photos.refresh(conn, http, lambda: "token")["failed"] == 1
        assert set(look(["ana@fixture.test", "ben@fixture.test"])) == {"ana@fixture.test"}
        left = conn.execute("SELECT user_id FROM profile_photos ORDER BY 1").fetchall()
        assert [r["user_id"] for r in left] == ["u1", "u2", "u3"]

        state["photos"] = {"u1": {"small": 403}}
        with pytest.raises(PermissionError):
            photos.refresh(conn, http, lambda: "token")
        conn.rollback()
        assert look(["ana@fixture.test"])
