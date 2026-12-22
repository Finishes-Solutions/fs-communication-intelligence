"""Fireflies over GraphQL (``https://api.fireflies.ai/graphql``), bearer API key.

Read the company-visible transcript list and each meeting with optional analytics.

- the listing returns at most 50 transcripts per request and other integrators
  report unstable ``skip`` ordering, so a full page splits the date window in
  two (down to MIN_WINDOW) instead of trusting ``skip`` across a long period,
  and ids are de-duplicated;
- a rate-limited request answers HTTP 429 with ``Retry-After`` seconds, or a
  GraphQL error with code ``too_many_requests``;
- whether the key lists other team members' meetings depends on the key
  owner's Fireflies role, which only a real run can show.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Iterable, Iterator
from datetime import datetime, timedelta
from typing import Any

import httpx

from ci_fireflies.api import (
    LISTING_FIELDS,
    TRANSCRIPT_FIELDS,
    FirefliesError,
    FirefliesUser,
    Throttled,
    TranscriptNotFound,
    Unauthorized,
)

API_URL = "https://api.fireflies.ai/graphql"
PAGE = 50
MIN_WINDOW = timedelta(minutes=10)
MAX_PAGES = 200  # skip-paging stops here: 10,000 meetings in ten minutes is a fault
MAX_WAIT = 90.0  # longest single rate-limit pause; a longer one is raised to the caller
_AUTH_CODES = {"auth_failed", "invalid_arguments_auth", "forbidden", "unauthenticated"}
_MISSING_CODES = {"object_not_found", "not_found"}


def _iso(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%S.") + f"{moment.microsecond // 1000:03d}Z"


class HttpFirefliesClient:
    def __init__(
        self,
        api_key: str,
        *,
        url: str = API_URL,
        client: httpx.Client | None = None,
        sleep: Callable[[float], None] = time.sleep,
        retries: int = 3,
    ) -> None:
        self._url = url
        self._http = client or httpx.Client(timeout=60)
        self._headers = {"Authorization": f"Bearer {api_key}"}
        self._sleep = sleep
        self._retries = retries

    def _once(self, query: str, variables: dict[str, Any]) -> dict[str, Any]:
        try:
            response = self._http.post(
                self._url, json={"query": query, "variables": variables}, headers=self._headers
            )
        except httpx.HTTPError as exc:
            raise FirefliesError(f"transport_{type(exc).__name__}") from None
        if response.status_code == 429:
            raise Throttled(_seconds(response.headers.get("Retry-After")))
        if response.status_code in (401, 403):
            raise Unauthorized(f"http_{response.status_code}")
        try:
            payload = response.json()
        except ValueError:
            raise FirefliesError(f"http_{response.status_code}_not_json") from None
        errors = payload.get("errors") if isinstance(payload, dict) else None
        if errors:
            first = errors[0] if isinstance(errors[0], dict) else {}
            extensions = first.get("extensions") or {}
            code = str(first.get("code") or extensions.get("code") or "unknown").lower()
            if code == "too_many_requests":
                raise Throttled(_seconds(response.headers.get("Retry-After")))
            if code in _AUTH_CODES:
                raise Unauthorized(code)
            if code in _MISSING_CODES:
                raise TranscriptNotFound(code)
            raise FirefliesError(f"graphql_{code}")  # the code only: messages may quote input
        if response.status_code >= 400 or not isinstance(payload, dict):
            raise FirefliesError(f"http_{response.status_code}")
        return payload.get("data") or {}

    def _query(self, query: str, variables: dict[str, Any]) -> dict[str, Any]:
        for attempt in range(self._retries + 1):
            try:
                return self._once(query, variables)
            except Throttled as exc:
                if attempt == self._retries or exc.retry_after > MAX_WAIT:
                    raise
                self._sleep(exc.retry_after)
        raise AssertionError("unreachable")

    def list_users(self) -> list[FirefliesUser]:
        data = self._query("query { users { user_id email name is_admin } }", {})
        return [
            FirefliesUser(u["user_id"], u["email"].lower(), u.get("name"), bool(u.get("is_admin")))
            for u in data.get("users") or []
            if u.get("user_id") and u.get("email")
        ]

    def _page(self, since: datetime, until: datetime, skip: int) -> list[dict[str, Any]]:
        data = self._query(
            "query($from: DateTime, $to: DateTime, $limit: Int, $skip: Int) {"
            " transcripts(fromDate: $from, toDate: $to, limit: $limit, skip: $skip) {"
            f" {LISTING_FIELDS} }} }}",
            {"from": _iso(since), "to": _iso(until), "limit": PAGE, "skip": skip},
        )
        return list(data.get("transcripts") or [])

    def _window(self, since: datetime, until: datetime) -> Iterator[dict[str, Any]]:
        first = self._page(since, until, 0)
        if len(first) < PAGE:
            yield from first
            return
        if until - since > MIN_WINDOW:
            middle = since + (until - since) / 2
            yield from self._window(since, middle)
            yield from self._window(middle, until)
            return
        yield from first
        for page_no in range(1, MAX_PAGES):
            page = self._page(since, until, page_no * PAGE)
            yield from page
            if len(page) < PAGE:
                return
        raise FirefliesError("listing_too_long")

    def list_transcripts(self, *, since: datetime, until: datetime) -> Iterable[dict[str, Any]]:
        seen: set[str] = set()
        for transcript in self._window(since, until):
            tid = transcript.get("id")
            if tid and tid not in seen:
                seen.add(tid)
                yield transcript

    def get_transcript(self, transcript_id: str) -> dict[str, Any]:
        def fetch(fields: str) -> dict[str, Any]:
            return self._query(
                f"query($id: String!) {{ transcript(id: $id) {{ {fields} }} }}",
                {"id": transcript_id},
            )

        try:
            data = fetch(
                TRANSCRIPT_FIELDS + " analytics { speakers { speaker_id duration duration_pct "
                "word_count words_per_minute } }"
            )
        except Throttled, TranscriptNotFound:
            raise
        except FirefliesError as error:
            # Optional analytics can require a different Fireflies plan. Retry just
            # the base query on a field denial, never on transport/rate failures.
            if str(error) not in {
                "forbidden",
                "graphql_require_elevated_privilege",
                "graphql_feature_disabled",
                "graphql_graphql_validation_failed",
                "graphql_insufficient_scope",
                "graphql_payment_required",
            }:
                raise
            data = fetch(TRANSCRIPT_FIELDS)
        transcript = data.get("transcript")
        if not isinstance(transcript, dict):
            raise TranscriptNotFound("empty_answer")
        return transcript


def _seconds(value: str | None) -> float:
    try:
        return max(1.0, float(value)) if value else 60.0
    except ValueError:
        return 60.0
