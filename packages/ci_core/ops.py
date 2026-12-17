"""Operations state: the capture schedule, "run now" requests and run history.

The schedule lives in ``ci.ops_settings`` so the admin console (or ``ci
schedule``) can change it without redeploying. The ingestion app ticks every
five minutes and asks :func:`capture_decision` whether a capture is due.
Run history holds counts and codes only, never content.
"""

from __future__ import annotations

import json
import logging
import math
import re
import uuid
from dataclasses import asdict, dataclass, fields, replace
from datetime import date, datetime, time, timedelta
from typing import Any, Literal
from zoneinfo import ZoneInfo

import psycopg

from ci_core.db import Connection, required
from ci_core.operator import OperatorError, audit

log = logging.getLogger(__name__)

INTERVALS = (15, 30, 60, 120, 240, 720, 1440)
MAX_REQUEST_HOURS = 24 * 93  # a requested backfill; the scheduled window stays <= 744
# A capture older than this is presumed dead (the ingestion app stops a run after 2 hours).
RUNNING_CAPTURE_GRACE = timedelta(minutes=130)
Trigger = Literal["schedule", "manual", "backfill"]
# One backfill window spans at most this long (the same limit as a requested capture).
BACKFILL_MAX_WINDOW_DAYS = 93


@dataclass(frozen=True)
class Schedule:
    capture_enabled: bool
    capture_interval_min: int
    capture_window_hours: float
    active_start_hour: int
    active_end_hour: int
    weekdays_only: bool
    time_zone: str
    processing_enabled: bool
    run_requested_at: datetime | None
    run_requested_hours: float | None
    last_capture_started_at: datetime | None
    updated_at: datetime
    updated_by: str
    # Paid per-character checks; off only while testing (migration 0012).
    prompt_shield_enabled: bool = True
    masking_enabled: bool = True
    # Azure OpenAI chat deployment for classification (migration 0014); None keeps
    # the app setting AZURE_OPENAI_CHAT_DEPLOYMENT.
    chat_deployment: str | None = None
    # Reviewed emails shown to the classifier per call (migration 0023); 0 = off.
    review_examples: int = 6

    def public(self) -> dict[str, Any]:
        data = asdict(self)
        for key, value in data.items():
            if isinstance(value, datetime):
                data[key] = value.isoformat()
        return data


@dataclass(frozen=True)
class Decision:
    due: bool
    reason: str
    trigger: Trigger = "schedule"
    hours: float = 0.0


def capture_decision(schedule: Schedule, now: datetime) -> Decision:
    """Is a capture due now? A pending "run now" request always wins."""
    if schedule.run_requested_at is not None:
        hours = schedule.run_requested_hours or schedule.capture_window_hours
        return Decision(True, "run requested", "manual", hours)
    if not schedule.capture_enabled:
        return Decision(False, "capture is turned off")
    local = now.astimezone(ZoneInfo(schedule.time_zone))
    if schedule.weekdays_only and local.weekday() >= 5:
        return Decision(False, "weekend")
    if not schedule.active_start_hour <= local.hour < schedule.active_end_hour:
        return Decision(False, "outside active hours")
    last = schedule.last_capture_started_at
    # Ticks are 5 minutes apart; allow a minute of drift so an hourly
    # schedule does not slip to every 65 minutes.
    if last is not None and now - last < timedelta(minutes=schedule.capture_interval_min - 1):
        return Decision(False, "not due yet")
    return Decision(True, "due", "schedule", schedule.capture_window_hours)


def read_schedule(conn: Connection) -> Schedule:
    row = required(conn.execute("SELECT * FROM ops_settings WHERE id").fetchone())
    # Only known columns: a database migrated ahead of this code still reads.
    row = {k: v for k, v in row.items() if k in _FIELDS}
    row["capture_window_hours"] = float(row["capture_window_hours"])
    if row["run_requested_hours"] is not None:
        row["run_requested_hours"] = float(row["run_requested_hours"])
    return Schedule(**row)


_FIELDS = {f.name for f in fields(Schedule)}
_EDITABLE = {
    "capture_enabled",
    "capture_interval_min",
    "capture_window_hours",
    "active_start_hour",
    "active_end_hour",
    "weekdays_only",
    "time_zone",
    "processing_enabled",
    "prompt_shield_enabled",
    "masking_enabled",
    "chat_deployment",
    "review_examples",
}
DEPLOYMENT_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


def update_schedule(conn: Connection, actor: str, **changes: Any) -> Schedule:
    """Validate and save schedule changes (operator); audited with the changed fields."""
    unknown = set(changes) - _EDITABLE
    if unknown:
        raise OperatorError(f"unknown schedule fields: {', '.join(sorted(unknown))}")
    current = read_schedule(conn)
    if "chat_deployment" in changes:
        name = (changes["chat_deployment"] or "").strip() or None
        if name is not None and not DEPLOYMENT_NAME.match(name):
            raise OperatorError("a deployment name is letters, digits, '.', '_' or '-'")
        changes["chat_deployment"] = name
    proposed = replace(current, **changes)
    if proposed.capture_interval_min not in INTERVALS:
        raise OperatorError(f"interval must be one of {INTERVALS} minutes")
    if not 0 < proposed.capture_window_hours <= 744:
        raise OperatorError("window must be between 0 and 744 hours")
    if proposed.capture_window_hours * 60 < proposed.capture_interval_min:
        raise OperatorError("the window must cover the interval, or mail between runs is missed")
    examples = proposed.review_examples
    if isinstance(examples, bool) or not isinstance(examples, int) or not 0 <= examples <= 12:
        raise OperatorError("review examples must be a whole number from 0 to 12")
    if not 0 <= proposed.active_start_hour < proposed.active_end_hour <= 24:
        raise OperatorError("active hours must satisfy 0 <= start < end <= 24")
    try:
        ZoneInfo(proposed.time_zone)
    except Exception as exc:
        raise OperatorError(f"unknown time zone {proposed.time_zone!r}") from exc
    # Only what actually changes is written and audited (this also lets the console
    # save before migration 0012 adds the switch columns, while they stay on).
    changes = {k: v for k, v in changes.items() if getattr(current, k) != v}
    if not changes:
        return current
    assignments = ", ".join(f"{k} = %({k})s" for k in sorted(changes))
    conn.execute(
        f"UPDATE ops_settings SET {assignments}, updated_at = now(),"  # noqa: S608 - keys whitelisted
        " updated_by = %(actor)s WHERE id",
        {**changes, "actor": actor},
    )
    audit(
        conn,
        actor,
        "schedule_change",
        "ops_settings",
        None,
        {k: (str(v) if not isinstance(v, bool | int) else v) for k, v in changes.items()},
    )
    return read_schedule(conn)


def request_run(conn: Connection, actor: str, hours: float | None = None) -> None:
    """Ask for a capture at the next tick (within about 5 minutes)."""
    if hours is not None and not 0 < hours <= MAX_REQUEST_HOURS:
        raise OperatorError(f"hours must be between 0 and {MAX_REQUEST_HOURS} (93 days)")
    conn.execute(
        "UPDATE ops_settings SET run_requested_at = now(), run_requested_hours = %s WHERE id",
        (hours,),
    )
    audit(conn, actor, "capture_requested", "ops_settings", None, {"hours": hours})


def hours_since(day: str, now: datetime, time_zone: str = "America/Chicago") -> float:
    """Hours from midnight (local time) on ``day`` (YYYY-MM-DD) to ``now``, rounded up."""
    try:
        start = datetime.combine(date.fromisoformat(day), time(0), ZoneInfo(time_zone))
    except ValueError as exc:
        raise OperatorError("give the date as YYYY-MM-DD, e.g. 2026-09-01") from exc
    hours = math.ceil((now - start).total_seconds() / 3600)
    if hours <= 0:
        raise OperatorError("that date is in the future")
    if hours > MAX_REQUEST_HOURS:
        raise OperatorError(
            f"that is more than {MAX_REQUEST_HOURS // 24} days back;"
            " use `ci backfill plan --since DATE` for a longer period"
        )
    return float(hours)


def local_midnight(day: str, time_zone: str = "America/Chicago") -> datetime:
    """Midnight local time on ``day`` (YYYY-MM-DD) as an aware datetime."""
    try:
        return datetime.combine(date.fromisoformat(day), time(0), ZoneInfo(time_zone))
    except ValueError as exc:
        raise OperatorError("give the date as YYYY-MM-DD, e.g. 2025-01-01") from exc


# -- Backfill plans (migration 0025) --------------------------------------------
#
# A plan cuts a long period into windows of at most BACKFILL_MAX_WINDOW_DAYS. The
# ingestion app works through them newest first, one capture run each, whenever
# no scheduled or requested capture is due. A window that was running when the
# host stopped is put back to pending, because stored emails are skipped on a
# rerun. Nothing here holds content: dates, states, counts and codes only.


@dataclass(frozen=True)
class BackfillWindow:
    id: int
    plan_id: str
    since: datetime
    until: datetime
    state: str
    run_id: int | None = None
    error_code: str | None = None

    @property
    def hours(self) -> float:
        return (self.until - self.since).total_seconds() / 3600


def plan_windows(since: datetime, until: datetime, days: int) -> list[tuple[datetime, datetime]]:
    """Cut [since, until) into windows of ``days``, newest first; the oldest may be shorter."""
    if not 1 <= days <= BACKFILL_MAX_WINDOW_DAYS:
        raise OperatorError(f"window days must be between 1 and {BACKFILL_MAX_WINDOW_DAYS}")
    if until <= since:
        raise OperatorError("the end of the period must be after its start")
    windows = []
    end = until
    while end > since:
        start = max(since, end - timedelta(days=days))
        windows.append((start, end))
        end = start
    return windows


def plan_backfill(
    conn: Connection,
    actor: str,
    *,
    since_day: str,
    until_day: str | None,
    days: int,
    now: datetime,
    time_zone: str = "America/Chicago",
) -> dict[str, Any]:
    """Create the pending windows of a new plan (operator). One plan at a time: a plan
    with pending or running windows must be cancelled first."""
    since = local_midnight(since_day, time_zone)
    until = local_midnight(until_day, time_zone) if until_day else now
    if until > now:
        raise OperatorError("the end of the period is in the future")
    open_windows = conn.execute(
        "SELECT count(*) AS n FROM ops_backfill_windows WHERE state IN ('pending', 'running')"
    ).fetchone()
    if open_windows and open_windows["n"]:
        raise OperatorError(
            f"a backfill with {open_windows['n']} unfinished window(s) exists;"
            " `ci backfill status` shows it, `ci backfill cancel` stops it"
        )
    windows = plan_windows(since, until, days)
    plan_id = str(uuid.uuid4())
    for start, end in windows:
        conn.execute(
            "INSERT INTO ops_backfill_windows (plan_id, since, until, created_by)"
            " VALUES (%s, %s, %s, %s)",
            (plan_id, start, end, actor),
        )
    summary = {
        "plan_id": plan_id,
        "since": since.isoformat(),
        "until": until.isoformat(),
        "windows": len(windows),
        "window_days": days,
    }
    audit(conn, actor, "backfill_planned", "ops_backfill_windows", plan_id, summary)
    return summary


def _window(row: dict[str, Any]) -> BackfillWindow:
    return BackfillWindow(
        id=int(row["id"]),
        plan_id=str(row["plan_id"]),
        since=row["since"],
        until=row["until"],
        state=row["state"],
        run_id=row["run_id"],
        error_code=row["error_code"],
    )


_WINDOW_COLUMNS = "id, plan_id, since, until, state, run_id, error_code"


def next_backfill_window(conn: Connection) -> BackfillWindow | None:
    """The newest pending window, or None. Does not claim it."""
    row = conn.execute(
        f"SELECT {_WINDOW_COLUMNS} FROM ops_backfill_windows WHERE state = 'pending'"  # noqa: S608
        " ORDER BY until DESC LIMIT 1"
    ).fetchone()
    return _window(row) if row else None


def claim_backfill_window(conn: Connection, now: datetime) -> BackfillWindow | None:
    """Claim the newest pending window and record its capture run; the caller commits.
    Returns None when nothing is pending (or another worker holds the row)."""
    row = conn.execute(
        f"SELECT {_WINDOW_COLUMNS} FROM ops_backfill_windows WHERE state = 'pending'"  # noqa: S608
        " ORDER BY until DESC LIMIT 1 FOR UPDATE SKIP LOCKED"
    ).fetchone()
    if row is None:
        return None
    window = _window(row)
    run_id = start_run(conn, "capture", "backfill", round(window.hours, 2))
    conn.execute(
        "UPDATE ops_backfill_windows SET state = 'running', run_id = %s, started_at = %s"
        " WHERE id = %s",
        (run_id, now, window.id),
    )
    conn.execute("UPDATE ops_settings SET last_capture_started_at = %s WHERE id", (now,))
    return replace(window, state="running", run_id=run_id)


def finish_backfill_window(
    conn: Connection,
    window: BackfillWindow,
    status: str,
    counts: dict[str, int],
    error_code: str | None = None,
) -> None:
    """Record the window's outcome and its run. ``partial`` (some mailboxes failed)
    counts as done: the emails of a failed mailbox are picked up by a later plan."""
    if window.run_id is not None:
        finish_run(conn, window.run_id, status, counts, error_code)
    state = "done" if status in ("succeeded", "partial") else "failed"
    conn.execute(
        "UPDATE ops_backfill_windows SET state = %s, finished_at = now(), counts = %s,"
        " error_code = %s WHERE id = %s",
        (state, json.dumps(counts), error_code, window.id),
    )


def requeue_stale_windows(conn: Connection) -> int:
    """Windows still 'running' whose capture run has ended (closed as stale, or
    failed before the window was finished) go back to pending for a rerun."""
    rows = conn.execute(
        "UPDATE ops_backfill_windows w SET state = 'pending', run_id = NULL, started_at = NULL,"
        " error_code = 'rerun_after_' || coalesce(r.error_code, r.status)"
        " FROM ops_runs r WHERE w.state = 'running' AND r.id = w.run_id"
        " AND r.status <> 'running' RETURNING w.id"
    ).fetchall()
    return len(rows)


def cancel_backfill(conn: Connection, actor: str) -> int:
    """Pending windows become cancelled (a running one finishes its capture). Operator."""
    rows = conn.execute(
        "UPDATE ops_backfill_windows SET state = 'cancelled', finished_at = now()"
        " WHERE state = 'pending' RETURNING id"
    ).fetchall()
    audit(conn, actor, "backfill_cancelled", "ops_backfill_windows", None, {"windows": len(rows)})
    return len(rows)


def retry_failed_windows(conn: Connection, actor: str) -> int:
    rows = conn.execute(
        "UPDATE ops_backfill_windows SET state = 'pending', run_id = NULL, started_at = NULL,"
        " finished_at = NULL WHERE state = 'failed' RETURNING id"
    ).fetchall()
    audit(conn, actor, "backfill_retried", "ops_backfill_windows", None, {"windows": len(rows)})
    return len(rows)


def backfill_status(conn: Connection) -> dict[str, Any]:
    """Counts per state, the period still pending, the running window and recent outcomes."""
    states = {
        r["state"]: int(r["n"])
        for r in conn.execute(
            "SELECT state, count(*) AS n FROM ops_backfill_windows GROUP BY state"
        ).fetchall()
    }
    pending = conn.execute(
        "SELECT min(since) AS since, max(until) AS until FROM ops_backfill_windows"
        " WHERE state = 'pending'"
    ).fetchone()
    running = conn.execute(
        f"SELECT {_WINDOW_COLUMNS}, started_at FROM ops_backfill_windows"  # noqa: S608
        " WHERE state = 'running' ORDER BY started_at DESC LIMIT 1"
    ).fetchone()
    done = conn.execute(
        "SELECT since, until, state, started_at, finished_at, counts, error_code"
        " FROM ops_backfill_windows WHERE state IN ('done', 'failed')"
        " ORDER BY finished_at DESC LIMIT 10"
    ).fetchall()
    return {
        "states": states,
        "pending_since": pending["since"].isoformat() if pending and pending["since"] else None,
        "pending_until": pending["until"].isoformat() if pending and pending["until"] else None,
        "running": _jsonable(running) if running else None,
        "recent": [_jsonable(r) for r in done],
    }


def capture_in_progress(conn: Connection, now: datetime) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM ops_runs WHERE kind = 'capture' AND status = 'running'"
            " AND started_at > %s LIMIT 1",
            (now - RUNNING_CAPTURE_GRACE,),
        ).fetchone()
        is not None
    )


def begin_capture(conn: Connection, decision: Decision, now: datetime) -> int:
    """Record the start and clear any "run now" request; the caller commits."""
    conn.execute(
        "UPDATE ops_settings SET last_capture_started_at = %s, run_requested_at = NULL,"
        " run_requested_hours = NULL WHERE id",
        (now,),
    )
    return start_run(conn, "capture", decision.trigger, decision.hours)


def close_stale_runs(conn: Connection, kind: str, older_than: timedelta, now: datetime) -> int:
    """Mark runs of ``kind`` still 'running' after ``older_than`` as failed (code
    ``stale_run``): their worker was stopped without recording an end (a restart,
    a deploy, the host's time limit), and the history should not show them forever."""
    rows = conn.execute(
        "UPDATE ops_runs SET status = 'failed', finished_at = %s, error_code = 'stale_run'"
        " WHERE kind = %s AND status = 'running' AND started_at < %s RETURNING id",
        (now, kind, now - older_than),
    ).fetchall()
    return len(rows)


def update_run_counts(conn: Connection, run_id: int, counts: dict[str, int]) -> None:
    """Counts so far for a run still in progress (the console shows them live)."""
    conn.execute(
        "UPDATE ops_runs SET counts = %s WHERE id = %s AND status = 'running'",
        (json.dumps(counts), run_id),
    )


def start_run(conn: Connection, kind: str, trigger: Trigger, hours: float | None = None) -> int:
    row = required(
        conn.execute(
            "INSERT INTO ops_runs (kind, trigger, window_hours) VALUES (%s, %s, %s) RETURNING id",
            (kind, trigger, hours),
        ).fetchone()
    )
    return int(row["id"])


def finish_run(
    conn: Connection,
    run_id: int,
    status: str,
    counts: dict[str, int],
    error_code: str | None = None,
) -> None:
    conn.execute(
        "UPDATE ops_runs SET finished_at = now(), status = %s, counts = %s, error_code = %s"
        " WHERE id = %s",
        (status, json.dumps(counts), error_code, run_id),
    )


def recent_runs(conn: Connection, limit: int = 50, offset: int = 0) -> list[dict[str, Any]]:
    """The newest runs; ``offset`` skips that many (the console's "Load More")."""
    rows = conn.execute(
        "SELECT id, kind, trigger, window_hours, started_at, finished_at, status, counts,"
        " error_code FROM ops_runs ORDER BY started_at DESC, id DESC LIMIT %s OFFSET %s",
        (max(1, min(limit, 501)), max(0, offset)),
    ).fetchall()
    return [_jsonable(r) for r in rows]


# The rows of ci.ops_counts (migration 0038): one per counting view.
COUNT_NAMES = frozenset({"versions", "failures", "labels", "extraction", "originals", "coverage"})


# A recount runs the six counting views once; past this it is stopped and the
# old counts stay (the run that called it is not held up longer).
REFRESH_TIMEOUT = "3min"


def refresh_counts(conn: Connection, *, changed: bool = False) -> bool:
    """Recount the stored dashboard and coverage counts (``ci.refresh_ops_counts``,
    ingestion role). It recounts when a run has finished since the last recount
    (``ops_runs``), or when ``changed`` says the caller did work that records no
    run (the CLI), and the last recount is at least 5 minutes old; otherwise it
    counts nothing, so calling it on every tick is cheap. True when it recounted;
    False when the counts are fresh enough, another session is recounting, the
    database has no migration 0038, or it failed. It never fails the run that
    calls it: a failure is logged by type and undone."""
    try:
        with conn.transaction():
            ready = conn.execute(
                "SELECT to_regprocedure('ci.refresh_ops_counts(interval, boolean)') IS NOT NULL"
                " AS ready"
            ).fetchone()
            if not ready or not ready["ready"]:
                return False
            conn.execute(f"SET LOCAL statement_timeout = '{REFRESH_TIMEOUT}'")
            done = conn.execute(
                "SELECT refresh_ops_counts(changed => %s) AS done", (changed,)
            ).fetchone()
            return bool(done and done["done"])
    except psycopg.Error as exc:
        log.warning("counts not refreshed: %s", type(exc).__name__)
        return False


def purge_audit_requests(conn: Connection, keep_days: int) -> int:
    """Empty what was asked (search words and other arguments) on activity-log
    rows older than ``keep_days`` (``ci.purge_audit_requests``, migration 0044).
    Returns how many rows were emptied; 0 without the migration or on failure.
    Like ``refresh_counts`` it never fails the run that calls it."""
    try:
        with conn.transaction():
            ready = conn.execute(
                "SELECT to_regprocedure('ci.purge_audit_requests(integer)') IS NOT NULL AS ready"
            ).fetchone()
            if not ready or not ready["ready"]:
                return 0
            conn.execute("SET LOCAL statement_timeout = '1min'")
            done = conn.execute(
                "SELECT purge_audit_requests(%s) AS emptied", (keep_days,)
            ).fetchone()
            return int(done["emptied"]) if done else 0
    except psycopg.Error as exc:
        log.warning("activity log not purged: %s", type(exc).__name__)
        return 0


def _stored_counts(conn: Connection) -> tuple[dict[str, list[dict[str, Any]]], str] | None:
    """The stored counts and when they were taken, or None to count live: without
    migration 0038, without the right to read the table, or before its first
    refresh. The check asks instead of trying, so no error is raised or caught."""
    readable = conn.execute(
        "SELECT coalesce(has_table_privilege(to_regclass('ci.ops_counts')::oid, 'SELECT'),"
        " false) AS readable"
    ).fetchone()
    if not readable or not readable["readable"]:
        return None
    found = conn.execute("SELECT name, rows, refreshed_at FROM ops_counts").fetchall()
    if {r["name"] for r in found} != COUNT_NAMES:
        return None
    as_of = min(r["refreshed_at"] for r in found)
    return {r["name"]: list(r["rows"]) for r in found}, as_of.isoformat()


def overview(conn: Connection) -> dict[str, Any]:
    """Counts only, for the dashboard (operator role).

    Message states, failures, labels and the two attachment counts come from the
    stored counts when they exist (``counts_as_of`` says when they were taken),
    otherwise from the live views (``counts_as_of`` is None): all from one or all
    from the other, never a mix. Mailboxes, the backlog and the email dates are
    always live."""

    def rows(sql: str) -> list[dict[str, Any]]:
        return [_jsonable(r) for r in conn.execute(sql).fetchall()]

    def by(count: str, found: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return sorted(found, key=lambda r: -r[count])  # as ORDER BY <count> DESC

    stored = _stored_counts(conn)
    if stored is not None:
        counts, as_of = stored
        labels = by("messages", counts["labels"])
        sections: dict[str, Any] = {
            "versions": by("versions", counts["versions"]),
            "failures": by("versions", counts["failures"]),
            "labels": [r for r in labels if r["decision"] == "yes"],
            "uncertain_labels": [r for r in labels if r["decision"] in ("review", "unresolved")],
            "extraction": by("attachments", counts["extraction"]),
            "originals": by("attachments", counts["originals"]),
            "counts_as_of": as_of,
        }
    else:
        sections = {
            "versions": rows("SELECT * FROM ops_version_states ORDER BY versions DESC"),
            "failures": rows("SELECT * FROM ops_failures ORDER BY versions DESC"),
            "labels": rows(
                "SELECT * FROM ops_label_counts WHERE decision = 'yes' ORDER BY messages DESC"
            ),
            "uncertain_labels": rows(
                "SELECT * FROM ops_label_counts"
                " WHERE decision IN ('review', 'unresolved')"
                " ORDER BY messages DESC"
            ),
            "extraction": rows("SELECT * FROM ops_extraction_counts ORDER BY attachments DESC"),
            "originals": rows("SELECT * FROM ops_original_counts ORDER BY attachments DESC"),
            "counts_as_of": None,
        }
    return {
        "mailboxes": rows("SELECT * FROM ops_mailbox_states ORDER BY mailboxes DESC"),
        "backlog": rows("SELECT * FROM ops_backlog")[0],
        "email_range": rows("SELECT * FROM ops_email_range")[0],
        **sections,
    }


def _jsonable(row: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in row.items():
        if isinstance(value, datetime):
            out[key] = value.isoformat()
        elif hasattr(value, "is_finite"):  # Decimal
            out[key] = float(value)
        else:
            out[key] = value
    return out
