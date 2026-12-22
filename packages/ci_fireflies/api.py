"""The Fireflies API surface capture uses, as an interface.

Two implementations share it: ``FixtureFirefliesClient`` (synthetic data, no
network) and ``HttpFirefliesClient`` (GraphQL). Capture depends only on this
module, so it runs unchanged against either.

Transcripts are passed around as the API's own JSON (field names in
``TRANSCRIPT_FIELDS``). They carry content (titles, sentences), so never log
them. Log ids, counts and reason codes only.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol

# Listing fields: enough to decide scope and exclusions before any transcript
# text is fetched.
LISTING_FIELDS = "id title date duration organizer_email host_email participants"

# One transcript, in full.
TRANSCRIPT_FIELDS = (
    "id title date duration organizer_email host_email participants transcript_url "
    "meeting_attendees { displayName email name } "
    "speakers { id name } "
    "sentences { index speaker_id speaker_name text start_time end_time } "
    "summary { overview action_items keywords short_summary }"
)


@dataclass(frozen=True)
class FirefliesUser:
    user_id: str
    email: str  # lowercase
    name: str | None
    is_admin: bool


class FirefliesError(Exception):
    """Base class. Messages carry ids and codes only, never content."""


class Unauthorized(FirefliesError):
    """The API key is missing, wrong or revoked."""


class TranscriptNotFound(FirefliesError):
    """The transcript was deleted, or the key may not read it."""


class Throttled(FirefliesError):
    """Rate limited: retry after ``retry_after`` seconds."""

    def __init__(self, retry_after: float) -> None:
        super().__init__(f"throttled; retry after {retry_after:g}s")
        self.retry_after = retry_after


class FirefliesClient(Protocol):
    def list_users(self) -> list[FirefliesUser]: ...

    def list_transcripts(self, *, since: datetime, until: datetime) -> Iterable[dict[str, Any]]:
        """Every transcript the key can list with a meeting date in [since, until),
        as LISTING_FIELDS, each id once. May be lazy."""
        ...

    def get_transcript(self, transcript_id: str) -> dict[str, Any]:
        """One transcript as TRANSCRIPT_FIELDS."""
        ...
