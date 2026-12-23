"""Ingestion Function App: capture on a schedule, and a processing drain.

The email timers tick every 5 minutes. The capture tick asks the schedule in the
database (set from the admin console or `ci schedule`) whether a capture is due
or was requested ("run now"); the processing tick drains captured mail. The app
settings CAPTURE_ENABLED and PROCESSING_ENABLED remain hard kill switches, and
the database mode (`ci mode set paused`) stops everything. See docs/DEPLOY_AZURE.md.
"""

import logging

import azure.functions as func

from ci_cli.scheduled import run_processing, scheduler_tick
from ci_core.logs import quiet
from ci_core.settings import load_settings

quiet()
app = func.FunctionApp()


@app.timer_trigger(schedule="0 */5 * * * *", arg_name="timer", use_monitor=True)
def capture(timer: func.TimerRequest) -> None:
    decision = scheduler_tick(load_settings())
    logging.info("capture tick: due=%s reason=%s", decision.due, decision.reason)


@app.timer_trigger(schedule="0 */5 * * * *", arg_name="timer", use_monitor=True)
def process(timer: func.TimerRequest) -> None:
    result = run_processing(load_settings())
    logging.info("processing finished: %s", result)


def _sync_provider(name: str, *, stream: str = "live") -> None:
    from ci_conversations.sync import account_for, backfill_pending, history_pending, sync
    from ci_core.db import connect

    settings = load_settings()
    if not (
        settings.conversation_sync and settings.capture_enabled and settings.processing_enabled
    ):
        return
    if stream in {"sms", "sms-reconcile"} and not settings.dialpad_sms_report_id:
        return
    if (
        stream not in {"live", "files", "names"}
        and not {
            "teams": settings.teams_history_enabled,
            "dialpad": settings.dialpad_history_enabled,
            "fireflies": settings.fireflies_history_enabled,
        }[name]
    ):
        return
    account = account_for(settings, name)
    if not account:
        return
    from ci_conversations import schedule

    with connect(role="ci_ingest") as conn:
        selected = conn.execute(
            """SELECT a.connection_id AS id FROM conversation_sources a
            JOIN source_connections c ON c.id=a.connection_id JOIN runtime_config r ON r.is_active
            WHERE a.enabled AND c.enabled AND a.dataset=ci.active_dataset()
              AND c.provider=ANY(r.enabled_providers) AND c.provider=%s AND c.account_ref=%s""",
            (name, account),
        ).fetchone()
        if not selected:
            return
        cid = selected["id"]
        # A session lock survives per-item commits and disappears on a worker restart.
        lock = conn.execute(
            "SELECT pg_try_advisory_lock(hashtextextended(%s,745005)) AS ok", (f"{cid}/{stream}",)
        ).fetchone()
        if not lock or not lock["ok"]:
            return
        if stream in {"history", "sms", "mms"} and not history_pending(conn, name, account, stream):
            return
        if stream == "backfill" and not backfill_pending(conn, name, account):
            return
        stamp = schedule.claim(conn, cid) if stream == "live" else None
        if stream == "live" and not stamp:
            return
        conn.commit()
        success = False
        try:
            counts = sync(settings, name, stream)
            success = True
            logging.info("conversation %s %s: %s", name, stream, counts)
        except Exception as exc:
            import traceback

            where = [(f.name, f.lineno) for f in traceback.extract_tb(exc.__traceback__)[-6:]]
            logging.error(
                "conversation %s %s failed: %s %s", name, stream, type(exc).__name__, where
            )
            raise RuntimeError(f"{name} {stream} incomplete") from None
        finally:
            if stamp:
                schedule.finish(conn, cid, stamp, success)


@app.timer_trigger(schedule="25 */3 * * * *", arg_name="timer", use_monitor=True)
def conversation_files(timer: func.TimerRequest) -> None:
    for provider in ("teams", "fireflies", "dialpad"):
        _sync_provider(provider, stream="files")


@app.timer_trigger(schedule="45 */10 * * * *", arg_name="timer", use_monitor=True)
def dialpad_mms_history(timer: func.TimerRequest) -> None:
    _sync_provider("dialpad", stream="mms")


@app.timer_trigger(schedule="50 */15 * * * *", arg_name="timer", use_monitor=True)
def dialpad_names(timer: func.TimerRequest) -> None:
    _sync_provider("dialpad", stream="names")


# Checks hourly, reads Microsoft 365 once a day.
@app.timer_trigger(schedule="30 25 * * * *", arg_name="timer", use_monitor=True)
def profile_photos(timer: func.TimerRequest) -> None:
    import httpx

    from ci_conversations import photos
    from ci_core.azure_auth import default_credential
    from ci_core.db import connect

    settings = load_settings()
    if not settings.capture_enabled:
        return
    scope = "https://graph.microsoft.com/.default"
    with connect(role="ci_ingest") as conn, httpx.Client(timeout=30) as http:
        if not photos.due(conn):
            return
        conn.commit()
        key = settings.dialpad_api_key.get_secret_value() if settings.dialpad_api_key else None
        counts = photos.refresh(
            conn, http, lambda: default_credential().get_token(scope).token, key
        )
    logging.info("profile photos: %s", counts)


# Independent triggers keep slow company exports out of the live path.
@app.timer_trigger(schedule="30 * * * * *", arg_name="timer", use_monitor=True)
def conversations(timer: func.TimerRequest) -> None:
    _sync_provider("teams")


@app.timer_trigger(schedule="15 */3 * * * *", arg_name="timer", use_monitor=True)
def teams_history(timer: func.TimerRequest) -> None:
    _sync_provider("teams", stream="history")


@app.timer_trigger(schedule="10 * * * * *", arg_name="timer", use_monitor=True)
def dialpad_calls(timer: func.TimerRequest) -> None:
    _sync_provider("dialpad")


@app.timer_trigger(schedule="40 */3 * * * *", arg_name="timer", use_monitor=True)
def dialpad_history(timer: func.TimerRequest) -> None:
    _sync_provider("dialpad", stream="history")


@app.timer_trigger(schedule="5 */3 * * * *", arg_name="timer", use_monitor=True)
def dialpad_sms_history(timer: func.TimerRequest) -> None:
    _sync_provider("dialpad", stream="sms")


@app.timer_trigger(schedule="0 10 6 * * *", arg_name="timer", use_monitor=True)
def dialpad_sms_reconcile(timer: func.TimerRequest) -> None:
    _sync_provider("dialpad", stream="sms-reconcile")


@app.timer_trigger(schedule="50 * * * * *", arg_name="timer", use_monitor=True)
def fireflies_poll(timer: func.TimerRequest) -> None:
    _sync_provider("fireflies")


@app.timer_trigger(schedule="20 */3 * * * *", arg_name="timer", use_monitor=True)
def fireflies_history(timer: func.TimerRequest) -> None:
    _sync_provider("fireflies", stream="history")


# A longer, one-time import requested with `ci conversations all backfill --days N`.
@app.timer_trigger(schedule="35 */3 * * * *", arg_name="timer", use_monitor=True)
def teams_backfill(timer: func.TimerRequest) -> None:
    _sync_provider("teams", stream="backfill")


@app.timer_trigger(schedule="55 */3 * * * *", arg_name="timer", use_monitor=True)
def dialpad_backfill(timer: func.TimerRequest) -> None:
    _sync_provider("dialpad", stream="backfill")


@app.timer_trigger(schedule="0 */3 * * * *", arg_name="timer", use_monitor=True)
def fireflies_backfill(timer: func.TimerRequest) -> None:
    _sync_provider("fireflies", stream="backfill")


@app.route(route="dialpad/sms", methods=["POST"], auth_level=func.AuthLevel.ANONYMOUS)
def dialpad_sms(req: func.HttpRequest) -> func.HttpResponse:
    import jwt

    from ci_cli.backends import processing_backends
    from ci_conversations.providers import sms_event
    from ci_conversations.sync import batch
    from ci_core.db import connect

    settings = load_settings()
    secret = settings.dialpad_sms_secret
    if not (
        settings.conversation_sync
        and settings.capture_enabled
        and settings.processing_enabled
        and secret
        and settings.dialpad_account_ref
    ):
        return func.HttpResponse(status_code=503)
    try:
        item = sms_event(req.get_body(), secret.get_secret_value())
    except jwt.InvalidTokenError, KeyError, TypeError, ValueError:
        return func.HttpResponse(status_code=401)
    with connect(role="ci_ingest") as conn:
        batch(
            conn,
            processing_backends(settings),
            "dialpad",
            settings.dialpad_account_ref,
            [item],
            "sms-live",
            item.occurred,
        )
    return func.HttpResponse(status_code=204)


@app.route(route="fireflies/meetings", methods=["POST"], auth_level=func.AuthLevel.ANONYMOUS)
def fireflies_meetings(req: func.HttpRequest) -> func.HttpResponse:
    from ci_cli.backends import fireflies_client
    from ci_conversations.pipeline import source
    from ci_conversations.providers import meeting_event, meeting_item
    from ci_conversations.sync import batch, live_meeting_backends
    from ci_core.db import connect

    settings = load_settings()
    secret = settings.fireflies_webhook_secret
    if not (
        settings.conversation_sync
        and settings.capture_enabled
        and settings.processing_enabled
        and secret
    ):
        return func.HttpResponse(status_code=503)
    try:
        mid = meeting_event(
            req.get_body(), req.headers.get("x-hub-signature", ""), secret.get_secret_value()
        )
    except KeyError, TypeError, ValueError:
        return func.HttpResponse(status_code=401)
    if mid:
        account = settings.fireflies_account_ref
        with connect(role="ci_ingest") as conn:
            source(conn, "fireflies", account)
            client = fireflies_client(settings)
            item = meeting_item(
                client.get_transcript(mid), {u.email: u for u in client.list_users()}
            )
            if item:
                batch(
                    conn,
                    live_meeting_backends(settings),
                    "fireflies",
                    account,
                    [item],
                    "meeting-live",
                    item.occurred,
                )
    return func.HttpResponse(status_code=204)


@app.route(route="dialpad/recap", methods=["POST"], auth_level=func.AuthLevel.ANONYMOUS)
def dialpad_recap(req: func.HttpRequest) -> func.HttpResponse:
    import jwt

    from ci_conversations.recaps import receive
    from ci_conversations.sync import meeting_backends
    from ci_core.db import connect

    s = load_settings()
    secret = s.dialpad_recap_secret
    if not (
        secret
        and s.conversation_sync
        and s.capture_enabled
        and s.processing_enabled
        and s.dialpad_account_ref
    ):
        return func.HttpResponse(status_code=503)
    try:
        with connect(role="ci_ingest") as conn:
            receive(
                conn,
                meeting_backends(s),
                s.dialpad_account_ref,
                req.get_body(),
                secret.get_secret_value(),
            )
    except jwt.InvalidTokenError, KeyError, TypeError, ValueError:
        return func.HttpResponse(status_code=401)
    return func.HttpResponse(status_code=204)
