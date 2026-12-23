"""Provider reads. No URL, credential, scope or clock is taken from message text."""

from __future__ import annotations

import hmac
import json
import logging
import re
import time
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from html import unescape
from html.parser import HTMLParser
from typing import Any
from urllib.parse import quote

import httpx
import jwt

from ci_conversations.pipeline import Item, Line
from ci_fireflies.analytics import measurements
from ci_fireflies.api import FirefliesClient, FirefliesUser, TranscriptNotFound, Unauthorized
from ci_fireflies.capture import listed_addresses, notes, occurred_at, segments
from ci_processing.redaction import mask_credentials

log = logging.getLogger(__name__)
Row = dict[str, Any]
GRAPH = "https://graph.microsoft.com/v1.0/"
DIALPAD = "https://dialpad.com/api/v2/"


def instant(value: Any) -> datetime:
    if isinstance(value, str) and not value.isdigit():
        when = datetime.fromisoformat(value)
        if when.tzinfo is None:
            raise ValueError("Missing time zone")
        return when.astimezone(UTC)
    return datetime.fromtimestamp(float(value) / (1000 if float(value) > 1e11 else 1), UTC)


class Plain(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []
        self.attachments: set[str] = set()
        self.attachment_depth = 0

    def handle_data(self, data: str) -> None:
        if not self.attachment_depth:
            self.parts.append(data)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "attachment":
            if not self.attachment_depth and (ident := dict(attrs).get("id")):
                self.attachments.add(ident)
            self.attachment_depth += 1
        elif not self.attachment_depth and tag in {"br", "p", "div", "li"}:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag == "attachment" and self.attachment_depth:
            self.attachment_depth -= 1


def _label(value: Any) -> str:
    return mask_credentials(" ".join(str(value or "").split())[:255])[0]


def _person(name: Any, address: Any) -> Row:
    return {"name": _label(name), "address": _label(address).lower()}


def uploads(m: Row) -> dict[str, str]:
    # Both the attachment object and its explicit message tag are required.
    # Ignore unfurled link previews, meeting cards, quotes, and ordinary anchors.
    names: dict[str, str] = {}
    raw = (m.get("body") or {}).get("content") or ""
    tags = Plain()
    tags.feed(raw)
    body = unescape(raw)
    for a in m.get("attachments") or []:
        if not isinstance(a, dict) or a.get("contentType") != "reference":
            continue
        # Graph can also represent a pasted rich link as a reference. A
        # paperclip upload uses an attachment element, not an inline URL.
        if a.get("id") not in tags.attachments or (a.get("contentUrl") and a["contentUrl"] in body):
            continue
        name = _label(a.get("name"))
        if name and "://" not in name and name not in names:
            names[name] = a.get("contentUrl") or ""
    return names


def team_message(
    m: Row,
    roster: list[Row],
    addresses: dict[str, str],
    *,
    names: dict[str, str] | None = None,
    room: Row | None = None,
) -> Item:
    names = names or {}
    room = room or {}
    dt = instant(m["createdDateTime"])
    channel = m.get("channelIdentity") or {}
    chat = m.get("chatId")
    scope = chat or f"{channel['teamId']}/{channel['channelId']}"
    origin = m.get("from") or {}
    sender = origin.get("user") or origin.get("application") or {}
    author = (origin.get("user") or {}).get("id")
    sender_email = addresses.get(author or "", "")
    recipients: dict[str, Row] = {}
    people = {addresses.get(author or "", "")}
    complete = bool(chat and roster)
    for p in roster:
        start = p.get("visibleHistoryStartDateTime")
        address = addresses.get(p.get("userId", "")) or p.get("email")
        if address and ((start and instant(start) <= dt) or p.get("userId") == author):
            people.add(address.lower())
            if p.get("userId") != author and address.lower() != sender_email:
                recipients[address.lower()] = _person(
                    p.get("displayName") or names.get(p.get("userId", "")), address
                )
        else:
            complete = False
    body = m.get("body") or {}
    text = body.get("content") or ""
    if body.get("contentType", "").lower() == "html":
        parser = Plain()
        parser.feed(text)
        text = "".join(parser.parts)
    key = quote(chat or channel["channelId"], safe="")
    message = quote(str(m["id"]), safe="")
    link = f"https://teams.microsoft.com/l/message/{key}/{message}"
    if chat:
        link += "?context=" + quote('{"contextType":"chat"}', safe="")
    else:
        link += "?groupId=" + quote(channel["teamId"], safe="")
        link += "&parentMessageId=" + quote(str(m.get("replyToId") or m["id"]), safe="")
    files = list(uploads(m))
    kind = room.get("chatType") if chat else "channel"
    if kind not in ("group", "meeting", "oneOnOne", "channel"):
        kind = "chat"
    details = {
        "sender": _person(sender.get("displayName") or names.get(author or ""), sender_email),
        "recipients": list(recipients.values()),
        "room_type": kind,
        "room": _label(room.get("topic") or room.get("displayName")),
        "team": _label(room.get("team")),
        "reply": bool(m.get("replyToId")),
        "link": link,
        "files": files,
        "file_only": bool(files and not text.strip()),
    }
    if details["file_only"]:
        text = "Shared files: " + ", ".join(files)
    return Item(
        f"{scope}/{m.get('replyToId') or '-'}/{m['id']}",
        "chat_message" if chat else "channel_message",
        "teams_chat" if chat else "teams_channel",
        scope,
        scope,
        dt,
        instant(m.get("lastModifiedDateTime") or m["createdDateTime"]),
        m.get("subject") or "Teams message",
        tuple(sorted(people)),
        complete,
        (Line(text),),
        bool(m.get("deletedDateTime")),
        details=details,
    )


def teams(
    http: httpx.Client,
    token: Callable[[], str],
    since: datetime,
    until: datetime,
    *,
    directory_token: Callable[[], str] | None = None,
    resume: dict[str, datetime] | None = None,
    mark: Callable[[str, str | None], None] | None = None,
) -> Iterator[Item]:
    def pages(path: str, params: Row | None = None) -> Iterator[Row]:
        credential = directory_token if path == "users" and directory_token else token
        url = GRAPH + path
        seen = set()
        while url:
            if not url.startswith(GRAPH) or url in seen:
                raise ValueError("Invalid Graph page")
            seen.add(url)
            for attempt in range(4):
                resp = http.get(
                    url, params=params, headers={"Authorization": "Bearer " + credential()}
                )
                if resp.status_code not in {429, 503} or attempt == 3:
                    break
                delay = resp.headers.get("Retry-After", "")
                wait = int(delay) if delay.isdecimal() else 2 ** (attempt + 1)
                if wait > 90:
                    break
                time.sleep(max(1, wait))
            resp.raise_for_status()
            page = resp.json()
            yield from page["value"]
            url = page.get("@odata.nextLink")
            params = None

    directory = list(
        pages("users", {"$select": "id,mail,userPrincipalName,displayName", "$top": 999})
    )
    addresses = {
        u["id"]: (u.get("mail") or u.get("userPrincipalName") or "").lower() for u in directory
    }
    names = {u["id"]: u.get("displayName") or "" for u in directory}
    team_names = {t["id"]: t.get("displayName") or "" for t in pages("teams")}
    paths = [f"teams/{quote(tid, safe='')}/channels/getAllMessages" for tid in team_names]
    paths.extend(f"users/{quote(uid, safe='')}/chats/getAllMessages" for uid in addresses)

    def stamp(time: datetime) -> str:
        return time.isoformat(timespec="milliseconds").replace("+00:00", "Z")

    query: Row = {"$top": 50}
    rosters: dict[str, list[Row]] = {}
    roster_failures: dict[str, httpx.HTTPStatusError] = {}
    seen = set()

    rooms: dict[str, Row] = {}
    channels: dict[str, dict[str, Row]] = {}

    def room_for(row: Row) -> Row:
        # Names are optional. Message/roster failures are still checkpointed as gaps.
        if row.get("deletedDateTime"):
            return {}
        if chat := row.get("chatId"):
            if chat not in rooms:
                resp = http.get(
                    GRAPH + "chats/" + quote(chat, safe=""),
                    headers={"Authorization": "Bearer " + token()},
                )
                if resp.status_code not in {403, 404}:
                    resp.raise_for_status()
                    rooms[chat] = resp.json()
                else:
                    rooms[chat] = {}
            return rooms[chat]
        channel = row.get("channelIdentity") or {}
        team = channel.get("teamId", "")
        if team not in channels:
            try:
                channels[team] = {
                    c["id"]: c
                    for c in pages(
                        "teams/" + quote(team, safe="") + "/channels",
                        {"$select": "id,displayName"},
                    )
                }
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code not in {403, 404}:
                    raise
                channels[team] = {}
        info = channels[team].get(channel.get("channelId", ""), {})
        return {"displayName": info.get("displayName"), "team": team_names.get(team)}

    def partition(path: str, start: datetime) -> Iterator[Item]:
        query["$filter"] = (
            f"lastModifiedDateTime gt {stamp(start - timedelta(milliseconds=1))}"
            f" and lastModifiedDateTime lt {stamp(until)}"
        )
        roster_error = None
        for row in pages(path, query):
            chat = row.get("chatId")
            if chat and chat not in rosters and not row.get("deletedDateTime"):
                if chat not in roster_failures:
                    try:
                        rosters[chat] = list(pages("chats/" + quote(chat, safe="") + "/members"))
                    except httpx.HTTPStatusError as exc:
                        if exc.response.status_code not in {403, 404}:
                            raise
                        roster_failures[chat] = exc
                if chat in roster_failures:
                    # Withhold this chat. Still read every other chat on every
                    # page, then leave the user checkpoint open for a retry.
                    roster_error = roster_failures[chat]
                    continue
            item = team_message(
                row, rosters.get(chat or "", []), addresses, names=names, room=room_for(row)
            )
            key = (item.native_id, item.modified)
            if key not in seen and start <= item.modified < until:
                seen.add(key)
                yield item
        if roster_error:
            raise roster_error

    failed = 0
    for path in paths:
        through = (resume or {}).get(path)
        if through and through >= until:
            continue
        start = max(since, through - timedelta(minutes=5)) if through else since
        try:
            yield from partition(path, start)
        except httpx.HTTPError as exc:
            if not mark:
                raise
            failed += 1
            code = (
                str(exc.response.status_code)
                if isinstance(exc, httpx.HTTPStatusError)
                else "transport"
            )
            if (
                code in {"403", "404"}
                and isinstance(exc, httpx.HTTPStatusError)
                and exc.request.url.path.endswith("/members")
            ):
                code = "roster_" + code
            mark(path, code)
            # Do not hammer an account when access or quota fails globally.
            if code in {"429", "401"}:
                break
        else:
            if mark:
                mark(path, None)
    if failed:
        raise RuntimeError(f"{failed} Teams partitions incomplete")


def _line_time(value: Any) -> datetime:
    # Dialpad transcript lines may omit the UTC suffix. Never infer a zone
    # for the source event time that controls history and signal eligibility.
    if isinstance(value, str) and "T" in value:
        dt = datetime.fromisoformat(value)
        if dt.tzinfo is None:
            return dt.replace(tzinfo=UTC)
    return instant(value)


def mms_name(url: str, index: int) -> str:
    ext = re.search(r"[.][a-z0-9]{1,8}$", url.lower())
    return f"Dialpad MMS {index + 1}" + (ext[0] if ext else ".bin")


def department(m: Row) -> str:
    """The shared line a call or text used. A person who answers it is the target."""
    for party in (m.get("entry_point_target"), m.get("target")):
        if party and party.get("type") in {"department", "office", "callcenter"}:
            return _label(party.get("name"))
    return ""


def dialpad_item(m: Row, lines: list[Row] | None = None, *, history: bool = False) -> Item:
    sms = lines is None
    when = instant(m["created_date" if sms else "date_started"])
    target = m.get("target") or m.get("entry_point_target") or {}
    contact = m.get("contact") or {}
    parties = [target, contact, *(m.get("members") or [])]
    addresses = tuple(sorted({str(p.get("email") or "").lower() for p in parties}))
    chunks: tuple[Line, ...]
    media: tuple[str, ...] = ()
    attachments: dict[str, Any] = {}
    if sms:
        # Never index the MMS download URL in text.
        text = m.get("text_content") or (
            (m.get("text") or "") if not m.get("mms_url") and not m.get("mms") else ""
        )
        urls = m.get("mms_url") or m.get("mms") or []
        if isinstance(urls, str):
            urls = [urls]
        if isinstance(urls, list):
            media = tuple(
                dict.fromkeys(
                    u
                    for u in urls
                    if isinstance(u, str)
                    and re.fullmatch(r"https://dialpad\.com/blob/[a-zA-Z0-9_-]+/[a-zA-Z0-9_.-]+", u)
                )
            )
        if media:
            names = [mms_name(u, i) for i, u in enumerate(media)]
            if text and any(u in text for u in media):
                for u in media:
                    text = text.replace(u, "").strip()
            attachments = {"files": names, "file_only": not bool(text.strip())}
            text = text or "Shared media: " + ", ".join(names)
        chunks = (Line(text),) if text else ()
    else:
        chunks = tuple(
            Line(
                r["content"],
                str(r.get("name") or ""),
                max(0, round((_line_time(r["time"]) - when).total_seconds() * 1000))
                if r.get("time")
                else None,
            )
            for r in lines or []
            if r.get("type", "transcript") == "transcript" and r.get("content")
        )
    scope = str(target.get("id") or m.get("target_id") or "unassigned")
    ident = m["id"] if sms else m["call_id"]
    if not ident:
        raise ValueError("Missing Dialpad identity")
    numbers = m.get("to_numbers") or m.get("to_number")
    if not numbers:
        numbers = m.get("internal_number" if m.get("direction") == "inbound" else "external_number")
    if not isinstance(numbers, list):
        numbers = [numbers]
    incoming = m.get("direction") == "inbound"
    sender_name = m.get("from_name") or (contact if incoming else target).get("name")
    recipient_name = (target if incoming else contact).get("name")
    if sms and m.get("direction") not in {"inbound", "outbound"}:
        sender_name = m.get("from_name")
        recipient_name = None
    return Item(
        ("sms:" if sms else "call:") + str(ident),
        "chat_message" if sms else "call",
        "dialpad_user",
        scope,
        target.get("email") or scope,
        when,
        instant(m.get("event_timestamp") or m.get("date_ended") or when.isoformat()),
        "Dialpad message" if sms else "Dialpad call",
        addresses,
        "" not in addresses and target.get("type", "user") == "user",
        chunks,
        historical=history,
        media=media,
        details={
            **attachments,
            "sender": _person(
                sender_name or m.get("caller_name"),
                m.get("from_number") or m.get("external_number")
                if m.get("direction") == "inbound"
                else m.get("from_number") or m.get("internal_number"),
            ),
            "recipients": [
                _person(recipient_name if len(numbers) == 1 else None, str(n).strip("[]' \""))
                for n in numbers
                if n
            ],
            "room": _label(target.get("name") or target.get("email")),
            "direction": _label(m.get("direction")),
            **({"department": shared} if (shared := department(m)) else {}),
        },
    )


def sms_event(raw: bytes, secret: str) -> Item:
    if not secret:
        raise ValueError("SMS verification unavailable")
    data = jwt.decode(raw.strip(), secret, algorithms=["HS256"])
    return dialpad_item(data)


def _dialpad_get(
    http: httpx.Client, path: str, headers: dict[str, str], params: Row | None = None
) -> httpx.Response:
    for attempt in range(4):
        response = http.get(DIALPAD + path, params=params, headers=headers)
        if response.status_code != 429 or attempt == 3:
            return response
        delay = response.headers.get("Retry-After", "")
        seconds = max(1, int(delay)) if delay.isdecimal() else 60
        if seconds > 90:
            return response
        time.sleep(seconds)
    raise AssertionError("unreachable")


def calls(
    http: httpx.Client,
    key: str,
    since: datetime,
    until: datetime,
    *,
    settled: set[str] | None = None,
) -> Iterator[Item]:
    headers = {"Authorization": "Bearer " + key}
    params: Row = {
        "started_after": int(since.timestamp() * 1000) - 1,
        "started_before": int(until.timestamp() * 1000),
    }
    seen = set()
    while True:
        response = _dialpad_get(http, "call", headers, params)
        response.raise_for_status()
        data = response.json()
        # Empty time windows return HTTP 200 and an empty object.
        if data == {}:
            return
        for call in data["items"]:
            if settled and str(call["call_id"]) in settled:
                continue
            if not since <= instant(call["date_started"]) < until:
                continue
            transcript = _dialpad_get(
                http, "transcripts/" + quote(str(call["call_id"]), safe=""), headers
            )
            if transcript.status_code == 404:
                yield dialpad_item(call, [])
            else:
                transcript.raise_for_status()
                result = transcript.json()
                if "call_id" in result and str(result["call_id"]) != str(call["call_id"]):
                    # A routed leg can return its entry point's transcript.
                    # Only index it under the original call and its own scope.
                    if result["call_id"] and any(
                        str(result["call_id"]) == str(call.get(field))
                        for field in ("entry_point_call_id", "master_call_id")
                    ):
                        continue
                    raise ValueError("Unexpected Dialpad transcript identity")
                if "lines" not in result and "call_id" not in result:
                    raise ValueError("Invalid Dialpad transcript")
                # Dialpad returns a successful ID-only response for some calls.
                yield dialpad_item(call, result.get("lines") or [])
        cursor = data.get("cursor")
        if not cursor:
            return
        if cursor in seen:
            raise ValueError("Repeated call cursor")
        params["cursor"] = cursor
        seen.add(cursor)


def meeting_event(body: bytes, signature: str, secret: str) -> str | None:
    if not secret or not hmac.compare_digest(
        "sha256=" + hmac.digest(secret.encode(), body, "sha256").hex(), signature
    ):
        raise ValueError("Invalid Fireflies signature")
    data = json.loads(body)
    if data["event"] != "meeting.transcribed":
        return None
    if not isinstance(data["meeting_id"], str) or not data["meeting_id"]:
        raise ValueError("Missing meeting ID")
    return str(data["meeting_id"])


def meeting_item(
    meeting: Row, users: dict[str, FirefliesUser], *, outside_hosts: bool = False
) -> Item | None:
    """``outside_hosts``: keep a meeting whose host has no Fireflies seat (someone who
    left, or another company), under a container of its own. For the archive only."""
    start = occurred_at(meeting)
    owner = next(
        (
            users[email]
            for k in ("organizer_email", "host_email")
            if (email := (meeting.get(k) or "").lower()) in users
        ),
        None,
    )
    host = (meeting.get("organizer_email") or meeting.get("host_email") or "").strip().lower()
    if not owner and outside_hosts and host:
        owner = FirefliesUser("host:" + host, host, None, False)
    if not owner:
        return None
    attendees = meeting.get("meeting_attendees") or []
    # Invited people alone are insufficient to unlock a recording.
    verified = {owner.email}
    verified.update(a["email"].lower() for a in attendees if a and a.get("email"))
    complete = bool(
        attendees
        and all(a and a.get("email") for a in attendees)
        and set(listed_addresses(meeting)) <= verified
    )
    return Item(
        str(meeting["id"]),
        "meeting",
        "fireflies_user",
        owner.user_id,
        owner.email,
        start,
        start,
        meeting.get("title") or "Meeting",
        tuple(sorted(verified)),
        complete,
        tuple(Line(text, label or "", a, b) for _, label, a, b, text in segments(meeting)),
        notes=notes(meeting),
        details={
            **measurements(meeting),
            "sender": _person(owner.name, owner.email),
            "recipients": [
                _person(a.get("displayName") or a.get("name"), a["email"])
                for a in attendees
                if a and a.get("email") and a["email"].lower() != owner.email
            ],
        },
    )


def meetings(
    client: FirefliesClient, since: datetime, until: datetime, *, archive: bool = False
) -> Iterator[Item]:
    users = {u.email: u for u in client.list_users()}
    if not users:
        raise ValueError("No visible Fireflies users")
    for listed in client.list_transcripts(since=since, until=until):
        try:
            transcript = client.get_transcript(listed["id"])
        except (TranscriptNotFound, Unauthorized) as exc:
            # Fireflies lists a few old meetings it then refuses to open. The key itself
            # just worked for the listing, so asking again cannot help. Any other refusal
            # (a rejected key) still stops the import.
            if not archive or (isinstance(exc, Unauthorized) and str(exc) != "forbidden"):
                raise
            log.warning("fireflies archive: skipped %s (%s)", listed["id"], exc)
            continue
        item = meeting_item(transcript, users, outside_hosts=archive)
        if item and since <= item.occurred < until:
            yield item
