"""Per-connection live polling. Existing backfills and signed pushes are independent."""

from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ci_core.db import Connection, required
from ci_core.operator import audit

INTERVALS = (5, 10, 15, 30, 60, 120, 240, 720, 1440)


def schedules(conn: Connection) -> list[dict[str, Any]]:
    return conn.execute(
        """SELECT c.provider, a.enabled AND c.enabled AS connected,
           coalesce(s.scheduled,true) AS scheduled,coalesce(s.interval_min,5) AS interval_min,
           coalesce(s.start_hour,0) AS start_hour,coalesce(s.end_hour,24) AS end_hour,
           coalesce(s.time_zone,'America/Chicago') AS time_zone,
           coalesce(s.weekdays_only,false) AS weekdays_only,s.requested_at,s.started_at,
           s.finished_at,s.last_status,coalesce(s.revision,0) AS revision,
           a.connection_id::text AS id,w.through_at
           FROM conversation_sources a JOIN source_connections c ON c.id=a.connection_id
           LEFT JOIN conversation_schedules s USING(connection_id)
           LEFT JOIN conversation_watermarks w ON w.connection_id=a.connection_id
              AND w.stream='live'
           WHERE a.dataset=ci.active_dataset() ORDER BY c.provider"""
    ).fetchall()


def update(conn: Connection, actor: str, body: dict[str, Any]) -> None:
    selected = next((r for r in schedules(conn) if r["id"] == body.get("id")), None)
    if not selected or not selected["connected"]:
        raise ValueError("Choose an active connection")
    cid = selected["id"]
    conn.execute(
        "INSERT INTO conversation_schedules(connection_id) VALUES (%s) ON CONFLICT DO NOTHING",
        (cid,),
    )
    if body.get("action") == "run":
        conn.execute(
            "UPDATE conversation_schedules SET requested_at=now() WHERE connection_id=%s", (cid,)
        )
        audit(conn, actor, "request_poll", "source_connection", cid)
        return
    if (
        body.get("action") != "save"
        or any(
            type(body.get(k)) is not int
            for k in ("interval_min", "start_hour", "end_hour", "revision")
        )
        or any(type(body.get(k)) is not bool for k in ("scheduled", "weekdays_only"))
    ):
        raise ValueError("Invalid schedule")
    if (
        body["interval_min"] not in INTERVALS
        or not 0 <= body["start_hour"] < body["end_hour"] <= 24
    ):
        raise ValueError("Check the interval and active hours")
    zone = body.get("time_zone")
    try:
        if not isinstance(zone, str):
            raise ValueError
        ZoneInfo(zone)
    except (ValueError, ZoneInfoNotFoundError) as exc:
        raise ValueError("Choose an IANA time zone") from exc
    if not conn.execute(
        """UPDATE conversation_schedules SET scheduled=%(scheduled)s,
        interval_min=%(interval_min)s,start_hour=%(start_hour)s,end_hour=%(end_hour)s,
        time_zone=%(time_zone)s,weekdays_only=%(weekdays_only)s,revision=revision+1
        WHERE connection_id=%(id)s AND revision=%(revision)s RETURNING revision""",
        body,
    ).fetchone():
        raise ValueError("Schedule changed. Refresh before saving.")
    audit(
        conn,
        actor,
        "change_poll_schedule",
        "source_connection",
        cid,
        {
            k: body[k]
            for k in (
                "scheduled",
                "interval_min",
                "start_hour",
                "end_hour",
                "time_zone",
                "weekdays_only",
            )
        },
    )


def due(row: dict[str, Any], now: datetime) -> bool:
    if row["requested_at"]:
        return True
    local = now.astimezone(ZoneInfo(row["time_zone"]))
    if not row["scheduled"] or (row["weekdays_only"] and local.weekday() >= 5):
        return False
    if not row["start_hour"] <= local.hour < row["end_hour"]:
        return False
    last: datetime | None = row["started_at"]
    if last is None:
        return True
    if row["interval_min"] == 1440:
        return last.astimezone(local.tzinfo).date() < local.date()
    return now.replace(second=0, microsecond=0) >= last.replace(
        second=0, microsecond=0
    ) + timedelta(minutes=row["interval_min"])


def claim(conn: Connection, cid: Any) -> datetime | None:
    conn.execute(
        "INSERT INTO conversation_schedules(connection_id) VALUES (%s) ON CONFLICT DO NOTHING",
        (cid,),
    )
    row = required(
        conn.execute(
            "SELECT * FROM conversation_schedules WHERE connection_id=%s FOR UPDATE", (cid,)
        ).fetchone()
    )
    now = datetime.now(UTC)
    if not due(row, now):
        return None
    conn.execute(
        """UPDATE conversation_schedules SET started_at=%s,requested_at=NULL,
        last_status='running',finished_at=NULL WHERE connection_id=%s""",
        (now, cid),
    )
    conn.commit()
    return now


def finish(conn: Connection, cid: Any, stamp: datetime, success: bool) -> None:
    conn.execute(
        """UPDATE conversation_schedules SET finished_at=now(),last_status=%s
        WHERE connection_id=%s AND started_at=%s""",
        ("completed" if success else "failed", cid, stamp),
    )
    conn.commit()
