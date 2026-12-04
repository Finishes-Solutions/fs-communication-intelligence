"""A Fireflies client over synthetic JSON (``tests/fixtures/fireflies``). No network."""

from __future__ import annotations

import copy
import json
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ci_fireflies.api import FirefliesError, FirefliesUser, TranscriptNotFound

DEFAULT_DIRECTORY = Path(__file__).resolve().parents[2] / "tests" / "fixtures" / "fireflies"
_LISTING = ("id", "title", "date", "duration", "organizer_email", "host_email", "participants")


def meeting_time(transcript: dict[str, Any]) -> datetime:
    """``date`` is the meeting start in epoch milliseconds."""
    return datetime.fromtimestamp(float(transcript["date"]) / 1000, UTC)


@dataclass
class FixtureFirefliesClient:
    users: list[FirefliesUser]
    transcripts: dict[str, dict[str, Any]]
    fail_ids: dict[str, FirefliesError] = field(default_factory=dict)  # test control
    fetched: list[str] = field(default_factory=list)  # ids read in full, for tests

    @classmethod
    def from_directory(cls, directory: Path | None = None) -> FixtureFirefliesClient:
        data = json.loads(((directory or DEFAULT_DIRECTORY) / "account.json").read_text())
        users = [
            FirefliesUser(u["user_id"], u["email"].lower(), u.get("name"), bool(u.get("is_admin")))
            for u in data["users"]
        ]
        return cls(users, {t["id"]: t for t in data["transcripts"]})

    def list_users(self) -> list[FirefliesUser]:
        return list(self.users)

    def list_transcripts(self, *, since: datetime, until: datetime) -> Iterable[dict[str, Any]]:
        for transcript in sorted(self.transcripts.values(), key=lambda t: t["date"]):
            if since <= meeting_time(transcript) < until:
                yield {key: transcript.get(key) for key in _LISTING}

    def get_transcript(self, transcript_id: str) -> dict[str, Any]:
        if transcript_id in self.fail_ids:
            raise self.fail_ids[transcript_id]
        if transcript_id not in self.transcripts:
            raise TranscriptNotFound(transcript_id)
        self.fetched.append(transcript_id)
        return copy.deepcopy(self.transcripts[transcript_id])
