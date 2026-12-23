"""The admin console: a static single-page app plus a JSON API, one Starlette app.

Every ``/api`` call needs an Entra delegated token for the search API
registration carrying the scope ``Communications.Console`` **and** the app role
``Communications.Admin`` (assigned to named people only). The one exception is
the read-only email page (``/read/<id>``) that MCP results and board links point
to: reading one email and downloading its files also accept the role
``Communications.Files``, for people who should open those links but not use
the console. What they can read still comes from their reader role. A missing
or invalid token gets 401; a valid token without the role gets 403. The browser signs in
with authorization code + PKCE (public SPA client, no secret) and sends the
token as a bearer header, so there are no cookies and no CSRF surface.

Operations (schedule, run history, scope, mode, requeue) run as database role
``ci_operator`` and are audited with the signed-in person as actor. Message
content goes through the same authorized retrieval code as the MCP tools
(``ci_search``, grants from the token's roles, audited per call), so the
console shows exactly what that person may read: restricted mail never.
Original attachment files (kept without malware scanning, CLAUDE.md section
3a) are served only for a message the caller may read, always as a download
with a sandboxing CSP, and typed from a short allow-list so a file can never
run as a page of this site.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import secrets
import time
from collections.abc import Awaitable, Callable
from contextlib import AbstractContextManager
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import quote

import psycopg
from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException
from starlette.middleware import Middleware
from starlette.middleware.gzip import DEFAULT_EXCLUDED_CONTENT_TYPES, GZipMiddleware
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from ci_admin import billing, calibration, connections, costs, lab, models, reports
from ci_admin import pages as console_pages
from ci_conversations import schedule as polling
from ci_core import ops
from ci_core.db import Connection, pooled, required
from ci_core.operator import (
    RISK_FIELDS,
    OperatorError,
    add_mail_rule,
    approve_all_enrolled,
    approve_mailbox,
    audit,
    exclude_mailbox,
    exclude_participant,
    hidden_knowledge,
    hide_knowledge,
    knowledge_entry,
    limit_reader,
    list_mail_rules,
    list_mailboxes,
    list_participant_exclusions,
    list_people,
    list_reader_limits,
    list_risk_fields,
    merge_knowledge,
    merge_knowledge_many,
    reclassify_knowledge,
    remove_mail_rule,
    rename_knowledge,
    revoke_direct_grant,
    set_knowledge_detail,
    set_mode,
    set_person,
    set_risk_fields,
    unmerge_knowledge,
)
from ci_core.runtime import RuntimeConfigError, active_config, eligible_mailboxes
from ci_core.settings import Settings
from ci_email.process import known_names, record_usage
from ci_processing import preview
from ci_processing.classification import (
    LABELS,
    LABELS_BY_NAME,
    POLICY_VERSION,
    Classifier,
    KnownName,
)
from ci_processing.embedding import Embedder
from ci_processing.knowledge import name_key
from ci_processing.originals import OriginalStore
from ci_processing.routing import PersonProfile
from ci_retrieval import activity, exports, file_links
from ci_retrieval import files as file_queries
from ci_retrieval import knowledge as kb
from ci_retrieval import reports as report_queries
from ci_retrieval import search as retrieval
from ci_retrieval.entra import EntraTokenVerifier
from ci_retrieval.identity import CONSOLE_VIEWER, READER_RISKS, Principal

log = logging.getLogger("ci.admin")

ADMIN_SCOPE = "Communications.Console"  # Entra refuses a scope and a role with one name
# Console admin: every page, and the only role that changes anything (schedule,
# mode, scope, mail rules, people, prices, models, knowledge corrections, label
# answers) or uses the paid Lab.
ADMIN_ROLE = "Communications.Admin"
# Console viewer (Matthew, 2026-11-18): reads mail, action items, risks, knowledge,
# reports and the overview, and changes nothing. Which mail it sees still follows
# the person's reading role (AI Search), as for an admin.
VIEWER_ROLE = CONSOLE_VIEWER
# Opens emails and files from links (the read-only page) without the console.
FILES_ROLE = "Communications.Files"
# The app roles the People page grants, by their short names (scripts/azure/people.sh).
ACCESS_ROLES = {
    "scoped": "Communications.Reader.Scoped",
    "console": ADMIN_ROLE,
    "viewer": VIEWER_ROLE,
    "search": "Communications.Reader.All",
    "own": "Communications.Reader.Own",
    "files": FILES_ROLE,
    # Project risks only, through the risk tools, without links (ci_retrieval.risk_access).
    "risks": READER_RISKS,
}
# The console's read-only pages: both console roles.
CONSOLE = (ADMIN_ROLE, VIEWER_ROLE)
# What the read-only email page calls: one email, its files and the label names.
READER_PAGE = (ADMIN_ROLE, VIEWER_ROLE, FILES_ROLE, "Communications.Reader.Scoped")
STATIC = Path(__file__).parent / "static"
# Console pages are plain paths (/reports, /messages?q=...); each returns the same
# single-page app, which reads the path. "check" is the old name of "review".
PAGES = (
    "conversations",
    "overview",
    "pipeline",
    "costs",
    "schedule",
    "mailboxes",
    "messages",
    "files",
    "search",
    "actionable",
    "unpublished",
    "activity",
    "risks",
    "reports",
    "review",
    "check",
    "knowledge",
    "lab",
    "connections",
    "people",
)

Connector = Callable[[str], AbstractContextManager[Connection]]
# Stored attachment files are sent as they are, never compressed again.
NO_GZIP_TYPES = ("application/pdf", "application/octet-stream", "image/*")
# Types the browser may preview; everything else is served as an opaque download.
PREVIEW_TYPES = {
    "application/pdf",
    "image/png",
    "image/jpeg",
    "image/gif",
    "image/webp",
    "text/plain",
    "text/csv",
}
MAX_FILE_BYTES = 30 * 1024 * 1024
# Why a listed action item was not really the person's (Label check).
ACTION_REASONS = (
    "not_for_person",
    "fyi_only",
    "automated",
    "group_email",
    "already_handled",
    "other",
)
Handler = Callable[[Request, Principal, dict[str, Any]], Any]

_CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data: blob:; "
    # graph.microsoft.com: the People page changes app role assignments in the
    # browser with the signed-in admin's own delegated Graph token (never the server's).
    "connect-src 'self' https://login.microsoftonline.com https://graph.microsoft.com; "
    "frame-src blob:; media-src blob:; "
    "object-src blob:; frame-ancestors 'none'; base-uri 'none'; form-action 'none'"
)
_HEADERS = [
    (b"content-security-policy", _CSP.encode()),
    (b"x-content-type-options", b"nosniff"),
    (b"referrer-policy", b"no-referrer"),
    (b"x-frame-options", b"DENY"),
    (b"strict-transport-security", b"max-age=31536000"),
    (b"cache-control", b"no-store"),
]


class SecurityHeaders:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                # A response may set its own (stricter) value, e.g. a file download.
                present = {k.lower() for k, _ in message.get("headers", [])}
                message["headers"] = list(message.get("headers", [])) + [
                    (k, v) for k, v in _HEADERS if k not in present
                ]
            await send(message)

        await self.app(scope, receive, with_headers)


class RequestTiming:
    """One log line per API call: method, path, status and milliseconds, so slow
    pages can be found in Application Insights. Never the query string (it can
    hold search text), headers or bodies."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not str(scope.get("path", "")).startswith("/api/"):
            await self.app(scope, receive, send)
            return
        status: list[int] = []
        started = time.monotonic()

        async def sending(message: Message) -> None:
            if message["type"] == "http.response.start":
                status.append(int(message["status"]))
            await send(message)

        try:
            await self.app(scope, receive, sending)
        finally:
            log.info(
                "admin request %s %s -> %s in %d ms",
                scope.get("method"),
                scope.get("path"),
                status[0] if status else "error",
                (time.monotonic() - started) * 1000,
            )


def _role_connect(role: str) -> AbstractContextManager[Connection]:
    """A pooled connection for the role (ci_core.db.ConnectionPool)."""
    return pooled(role)  # type: ignore[arg-type]


def _json(data: Any, status: int = 200) -> Response:
    return Response(
        json.dumps(data, default=_default, ensure_ascii=False),
        status_code=status,
        media_type="application/json",
    )


def _default(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.isoformat()
    if hasattr(value, "is_finite"):  # Decimal
        return float(value)
    if hasattr(value, "__dict__"):
        return value.__dict__
    return str(value)


def _actor(principal: Principal) -> str:
    return principal.upn or principal.oid


def _file_version(path: Path) -> str:
    """A short fingerprint of a file's contents, for cache-busting its URL."""
    return hashlib.sha256(path.read_bytes()).hexdigest()[:12]


def _versioned_index(versions: dict[str, str]) -> str:
    page = (STATIC / "index.html").read_text(encoding="utf-8")
    for name, version in versions.items():
        plain = f'"/{name}"'
        if plain not in page:
            raise RuntimeError(f"index.html no longer names /{name}")
        page = page.replace(plain, f'"/{name}?v={version}"')
    return page


def _int(request: Request, name: str, default: int, low: int, high: int) -> int:
    try:
        value = int(request.query_params.get(name, default))
    except ValueError as exc:
        raise HTTPException(400, f"{name} must be a number") from exc
    return max(low, min(value, high))


def _int_path(request: Request, name: str) -> int:
    try:
        return int(request.path_params[name])
    except ValueError as exc:
        raise HTTPException(404, "no such entry") from exc


def _float(value: Any, name: str) -> float | None:
    if value in (None, ""):
        return None
    try:
        return float(value)
    except (TypeError, ValueError) as exc:
        raise HTTPException(400, f"{name} must be a number") from exc


def build_admin_app(
    settings: Settings,
    embedder: Embedder,
    *,
    verifier: EntraTokenVerifier | None = None,
    connector: Connector = _role_connect,
    lab_backends: Callable[[], lab.LabBackends] | None = None,
    originals: OriginalStore | None = None,
    cost_client: billing.CostClient | None = None,
    deployment_lister: models.DeploymentLister | None = None,
    model_classifier: Callable[[str | None], Classifier] | None = None,
) -> Starlette:
    tenant = settings.entra_tenant_id or settings.graph_tenant_id or ""
    settings.require("search_api_client_id", "search_api_app_id_uri", "admin_spa_client_id")
    if not tenant:
        settings.require("entra_tenant_id")
    verifier = verifier or EntraTokenVerifier(
        tenant,
        settings.search_api_client_id or "",
        settings.search_api_app_id_uri or "",
        required_scope=ADMIN_SCOPE,
    )
    if verifier.required_scope != ADMIN_SCOPE:
        raise ValueError("the admin console needs a verifier for Communications.Console")
    _lab_cache: dict[str, lab.LabBackends] = {}  # by chat deployment
    if cost_client is None and settings.azure_subscription_id:
        cost_client = billing.CostClient(
            settings.azure_subscription_id, settings.azure_resource_group
        )
    openai_account = settings.azure_openai_account or models.account_name(
        settings.azure_openai_endpoint
    )
    if deployment_lister is None and settings.azure_subscription_id and openai_account:
        deployment_lister = models.DeploymentLister(
            settings.azure_subscription_id, settings.azure_resource_group, openai_account
        )

    asset_versions = {name: _file_version(STATIC / name) for name in ("app.js", "app.css")}
    index_html = _versioned_index(asset_versions)

    def classifier_for(deployment: str | None) -> Classifier:
        """A classifier on that chat deployment (None: the app setting), for a test call."""
        if model_classifier is not None:
            return model_classifier(deployment)
        from ci_cli import backends

        chosen = (
            settings.model_copy(update={"azure_openai_chat_deployment": deployment})
            if deployment
            else settings
        )
        return backends.classifier(chosen, lab_ready(deployment).meter)

    if originals is None:
        from ci_cli.backends import original_store

        originals = original_store(settings)

    def lab_ready(chat_deployment: str | None = None) -> lab.LabBackends:
        """Lab backends for the console's chosen chat model (built once per model)."""
        key = chat_deployment or ""
        if key not in _lab_cache:
            if lab_backends is not None:
                _lab_cache[key] = lab_backends()
            else:
                from ci_cli import backends
                from ci_processing.prefilter import allow_domains
                from ci_processing.usage import Meter

                meter = Meter()
                chosen = (
                    settings.model_copy(update={"azure_openai_chat_deployment": chat_deployment})
                    if chat_deployment
                    else settings
                )
                _lab_cache[key] = lab.LabBackends(
                    backends.screener(settings, meter),
                    backends.classifier(chosen, meter),
                    backends.redactor(settings, meter),
                    backends.person_router(chosen, meter),
                    meter=meter,
                    prefilter=settings.bulk_prefilter_enabled,
                    prefilter_allow_domains=allow_domains(settings.bulk_prefilter_allow_domains),
                )
        return _lab_cache[key]

    def lab_now() -> lab.LabBackends:
        """The lab's backends with the console's switches for the paid checks applied,
        as processing applies them (ci_cli.backends.with_switches)."""
        with connector("ci_operator") as conn:
            schedule = ops.read_schedule(conn)
        return lab.with_switches(lab_ready(schedule.chat_deployment), settings, schedule)

    async def authenticate(
        request: Request, allowed: tuple[str, ...] = (ADMIN_ROLE,)
    ) -> Principal | Response:
        header = request.headers.get("authorization", "")
        scheme, _, token = header.partition(" ")
        challenge = {"WWW-Authenticate": 'Bearer error="invalid_token"'}
        if scheme.lower() != "bearer" or not token:
            return JSONResponse({"error": "sign in"}, 401, headers=challenge)
        verified = await asyncio.to_thread(verifier.verify, token.strip())
        if verified is None:
            return JSONResponse({"error": "sign in again"}, 401, headers=challenge)
        principal = verified.principal()
        if not set(allowed) & set(principal.roles):
            log.info("admin refused: none of the roles %s", ", ".join(allowed))
            if VIEWER_ROLE in principal.roles:
                return JSONResponse({"error": "this needs console admin access"}, 403)
            return JSONResponse({"error": "you do not have access to this console"}, 403)
        if principal.risk_only:
            # Risk-only access never opens emails or files, even with the files role.
            log.info("admin refused: risk-only access")
            return JSONResponse({"error": "risk-only access cannot open emails or files"}, 403)
        return principal

    def need_page(principal: Principal, *pages: str) -> None:
        """Refuses a page an admin turned off for this person (migration 0059)."""
        if ADMIN_ROLE in principal.roles:
            return
        with connector("ci_operator") as conn:
            if not set(pages) & set(console_pages.allowed(conn, principal.oid)):
                raise HTTPException(403, "this page is not available to you")

    def endpoint(
        handler: Handler, allowed: tuple[str, ...] = (ADMIN_ROLE,), *pages: str
    ) -> Callable[[Request], Awaitable[Response]]:
        """``pages``: the console pages this call serves. The caller needs one of them."""

        async def run(request: Request) -> Response:
            principal = await authenticate(request, allowed)
            if isinstance(principal, Response):
                return principal
            body: dict[str, Any] = {}
            if request.method in ("POST", "PUT", "DELETE"):
                raw = await request.body()
                if raw:
                    try:
                        parsed = json.loads(raw)
                    except ValueError:
                        return JSONResponse({"error": "body must be JSON"}, 400)
                    if not isinstance(parsed, dict):
                        return JSONResponse({"error": "body must be a JSON object"}, 400)
                    body = parsed

            def call() -> Any:
                # The audit rows this call writes say it came from the console and,
                # while AUDIT_REQUEST_DAYS is above 0, what was asked: the path and
                # the query string (search words, filters). Never the body.
                asked = (
                    activity.request_of(request.url.path, dict(request.query_params))
                    if settings.audit_request_days > 0
                    else None
                )
                if pages:
                    need_page(principal, *pages)
                with activity.recording("console", asked):
                    return handler(request, principal, body)

            try:
                data = await run_in_threadpool(call)
            except HTTPException as exc:
                return JSONResponse({"error": exc.detail}, exc.status_code)
            except (OperatorError, ValueError, RuntimeConfigError) as exc:
                return JSONResponse({"error": str(exc)}, 400)
            return data if isinstance(data, Response) else _json(data)

        return run

    # ----- operations (ci_operator) ------------------------------------------

    def me(request: Request, principal: Principal, body: dict[str, Any]) -> Any:
        """The optional pages the signed-in person may open, for the menu."""
        if ADMIN_ROLE in principal.roles:
            return {"pages": list(console_pages.PAGES)}
        with connector("ci_operator") as conn:
            return {"pages": console_pages.allowed(conn, principal.oid)}

    def person_pages(request: Request, principal: Principal, body: dict[str, Any]) -> Any:
        with connector("ci_operator") as conn:
            if request.method == "POST":
                console_pages.save(conn, _actor(principal), body.get("oid"), body.get("pages"))
                conn.commit()
            return console_pages.inventory(conn)

    def overview(request: Request, principal: Principal, body: dict[str, Any]) -> Any:
        with connector("ci_operator") as conn:
            data = ops.overview(conn)
            data["schedule"] = ops.read_schedule(conn).public()
            data["runs"] = ops.recent_runs(conn, 10)
            data["mode"] = _mode(conn)
            if ADMIN_ROLE in principal.roles:
                data["conversation_coverage"] = conn.execute(
                    "SELECT * FROM ops_conversation_coverage"
                    " WHERE dataset=ci.active_dataset() ORDER BY provider,stream"
                ).fetchall()
                data["source_activity"] = conn.execute(
                    "SELECT * FROM ops_source_activity ORDER BY provider,kind,hours_ago"
                ).fetchall()
                data["source_schedules"] = [
                    {k: v for k, v in row.items() if k not in ("id", "revision")}
                    for row in polling.schedules(conn)
                ]
                data["enabled_providers"] = (
                    active_config(conn).enabled_providers if data["mode"]["mode"] else []
                )
        with connector("ci_search") as conn:
            data["coverage"] = retrieval.coverage(conn)
        return data

    def _mode(conn: Connection) -> dict[str, Any]:
        try:
            config = active_config(conn)
        except RuntimeConfigError:
            return {"mode": None, "revision": None, "eligible_mailboxes": 0}
        return {
            "mode": config.mode,
            "revision": config.revision,
            "eligible_mailboxes": len(eligible_mailboxes(conn)),
        }

    def runs(request: Request, principal: Principal, body: dict[str, Any]) -> Any:
        limit = _int(request, "limit", 50, 1, 500)
        offset = _int(request, "offset", 0, 0, 100_000)
        with connector("ci_operator") as conn:
            found = ops.recent_runs(conn, limit + 1, offset)
        return {"runs": found[:limit], "offset": offset, "has_more": len(found) > limit}

    def schedule(request: Request, principal: Principal, body: dict[str, Any]) -> Any:
        with connector("ci_operator") as conn:
            if request.method == "PUT":
                ops.update_schedule(conn, _actor(principal), **body)
                conn.commit()
            current = ops.read_schedule(conn)
            reviewed = required(
                conn.execute(
                    "SELECT count(DISTINCT communication_id) AS n FROM label_feedback"
                    " WHERE subject_kind = 'label'"
                ).fetchone()
            )["n"]
            return {
                "schedule": current.public(),
                "intervals": list(ops.INTERVALS),
                "next": ops.capture_decision(current, datetime.now(UTC)).reason,
                "reviewed_emails": reviewed,  # available as classifier examples
            }

    def source_schedules(request: Request, principal: Principal, body: dict[str, Any]) -> Any:
        with connector("ci_operator") as conn:
            if request.method == "PUT":
                polling.update(conn, _actor(principal), body)
                conn.commit()
            return {"sources": polling.schedules(conn), "intervals": polling.INTERVALS}

    def run_now(request: Request, principal: Principal, body: dict[str, Any]) -> Any:
        hours = _float(body.get("hours"), "hours")
        with connector("ci_operator") as conn:
            ops.request_run(conn, _actor(principal), hours)
            conn.commit()
        return {"requested": True, "hours": hours, "note": "Starts within about 5 minutes."}

    def mode(request: Request, principal: Principal, body: dict[str, Any]) -> Any:
        with connector("ci_operator") as conn:
            if request.method == "PUT":
                wanted = body.get("mode")
                if wanted not in ("test", "production", "paused"):
                    raise OperatorError("mode must be test, production or paused")
                if wanted == "production" and body.get("confirm") != "production":
                    raise OperatorError("switching to production needs confirm = 'production'")
                set_mode(conn, wanted, _actor(principal), note=body.get("note"))
                conn.commit()
            return _mode(conn)

    def mailboxes(request: Request, principal: Principal, body: dict[str, Any]) -> Any:
        with connector("ci_operator") as conn:
            return {
                "mailboxes": [m.__dict__ for m in list_mailboxes(conn)],
                "participant_exclusions": list_participant_exclusions(conn),
            }

    def mailbox_action(request: Request, principal: Principal, body: dict[str, Any]) -> Any:
        action = request.path_params["action"]
        actor = _actor(principal)
        address = str(body.get("address") or "")
        dataset = body.get("dataset", "test")
        if dataset not in ("test", "production"):
            raise OperatorError("dataset must be test or production")
        if dataset == "production" and body.get("confirm") != "production":
            raise OperatorError("production approvals need confirm = 'production'")
        with connector("ci_operator") as conn:
            result: dict[str, Any] = {"ok": True}
            if action == "include-all":
                result["approved"] = approve_all_enrolled(conn, dataset, actor)
            elif action == "include":
                approve_mailbox(conn, address, dataset, actor)
            elif action == "unapprove":
                approve_mailbox(conn, address, dataset, actor, revoke=True)
            elif action == "exclude":
                exclude_mailbox(conn, address, actor, reason=body.get("reason"))
            elif action == "unexclude":
                exclude_mailbox(conn, address, actor, revoke=True)
            elif action == "exclude-participant":
                exclude_participant(
                    conn, str(body.get("pattern") or ""), actor, reason=body.get("reason")
                )
            elif action == "unexclude-participant":
                exclude_participant(conn, str(body.get("pattern") or ""), actor, revoke=True)
            else:
                raise HTTPException(404, "unknown action")
            conn.commit()
            return result

    def unpublished(request: Request, principal: Principal, body: dict[str, Any]) -> Any:
        state = request.query_params.get("state") or None
        limit = _int(request, "limit", 100, 1, 1000)
        offset = _int(request, "offset", 0, 0, 100_000)
        with connector("ci_operator") as conn:
            rows = conn.execute(
                "SELECT communication_id::text, version_id::text, processing_state,"
                " hold_reason_code, last_error_code, occurred_at, mailbox, sender"
                " FROM ops_unpublished WHERE (%(state)s::text IS NULL"
                "  OR processing_state = %(state)s)"
                " ORDER BY occurred_at DESC, version_id LIMIT %(n)s OFFSET %(skip)s",
                {"state": state, "n": limit + 1, "skip": offset},
            ).fetchall()
        return {
            "note": "Metadata only: unpublished mail (held, restricted, bulk or failed) is never"
            " shown, including its subject.",
            "items": rows[:limit],
            "offset": offset,
            "has_more": len(rows) > limit,
        }

    def requeue(request: Request, principal: Principal, body: dict[str, Any]) -> Any:
        with connector("ci_operator") as conn:
            rows = conn.execute(
                "UPDATE communication_versions SET processing_state = 'fetched',"
                " last_error_code = NULL WHERE processing_state = 'failed' RETURNING id"
            ).fetchall()
            audit(
                conn,
                _actor(principal),
                "requeue_failed",
                "communication_versions",
                None,
                {"versions": len(rows)},
            )
            conn.commit()
        return {"requeued": len(rows), "note": "The process timer picks them up within 5 minutes."}

    # ----- content (ci_search, the caller's own grants) ----------------------

    def _day(request: Request, name: str) -> datetime | None:
        value = request.query_params.get(name)
        if not value:
            return None
        try:
            day = date.fromisoformat(value)
            return datetime(day.year, day.month, day.day, tzinfo=UTC)
        except ValueError as exc:
            raise HTTPException(400, f"{name} must be a date (YYYY-MM-DD)") from exc

    def _filters(request: Request) -> retrieval.Filters:
        q = request.query_params
        days = _float(q.get("since_days"), "since_days")
        # "from" and "to" are whole days (UTC), both included; "from" wins over since_days.
        first, last = _day(request, "from"), _day(request, "to")
        source = q.get("in") or None
        if source not in (None, "email", "documents"):
            raise HTTPException(400, "in must be email or documents")
        return retrieval.Filters(
            mailbox=q.get("mailbox") or None,
            sender=q.get("sender") or None,
            since=first or (datetime.now(UTC) - timedelta(days=days) if days else None),
            until=last + timedelta(days=1) if last else None,
            label=q.get("label") or None,
            property=q.get("property") or None,
            entity=q.get("entity") or None,
            source=source,
        )

    def photos(request: Request, principal: Principal, body: dict[str, Any]) -> Any:
        """Staff faces for the addresses already on the caller's page."""
        from ci_conversations.photos import lookup

        asked = body.get("addresses")
        if not isinstance(asked, list):
            asked = []
        with connector("ci_search") as conn:
            return {"photos": lookup(conn, [a for a in asked if isinstance(a, str)])}

    def conversation_search(request: Request, principal: Principal, body: dict[str, Any]) -> Any:
        from ci_retrieval import conversations

        q = request.query_params
        section = q.get("section", "") if q.get("view") == "shared" else ""
        if section == "reports":
            need_page(principal, "reports", "overview")  # the Overview's counts
        elif section in console_pages.PAGES:
            need_page(principal, section)
        elif q.get("source") == "risks":
            need_page(principal, "risks")
        with connector("ci_search") as conn:
            limit = _int(request, "limit", 20, 1, 25)
            offset = _int(request, "offset", 0, 0, 100000)
            if q.get("view") == "shared":
                from ci_retrieval import shared

                if section == "review" and ADMIN_ROLE not in principal.roles:
                    raise HTTPException(403, "this needs console admin access")
                result = shared.collection(
                    conn,
                    principal,
                    section,
                    q.get("source", "all"),
                    _int(request, "days", 30, 1, 366),
                    q.get("q", ""),
                    offset,
                    limit,
                )
                if section == "review" and result["rows"]:
                    with connector("ci_operator") as op:
                        answers = op.execute(
                            """SELECT communication_id::text AS id,subject,applies
                            FROM label_feedback WHERE reviewer=%s AND subject_kind='label'
                            AND communication_id=ANY(%s::uuid[])""",
                            (_actor(principal), [r["communication_id"] for r in result["rows"]]),
                        ).fetchall()
                    for r in result["rows"]:
                        r["answers"] = {
                            a["subject"]: a["applies"]
                            for a in answers
                            if a["id"] == r["communication_id"]
                        }
                return result
            if q.get("view") == "departments":
                return conversations.departments(conn, principal)
            if q.get("source") == "email":
                return conversations.email_cards(
                    conn, principal, embedder, q.get("q", ""), limit, offset
                )
            if any(q.get(k) and not retrieval._UUID.fullmatch(q[k]) for k in ("room", "id")):
                raise HTTPException(400, "Invalid conversation")
            if q.get("view") == "files" and q.get("id"):
                return conversations.file_list(conn, principal, q["id"])
            if q.get("view") in ("thread_files", "thread_search", "thread_analytics"):
                if not q.get("id"):
                    raise HTTPException(400, "Select a conversation")
                if q["view"] == "thread_analytics":
                    return conversations.thread_analytics(
                        conn, principal, q["id"], q.get("zone", "UTC")
                    )
                if len(q.get("q", "")) > 300:
                    raise HTTPException(400, "Use up to 300 characters")
                return conversations.thread_matches(
                    conn,
                    principal,
                    q["id"],
                    files=q["view"] == "thread_files",
                    query=q.get("q", ""),
                    offset=offset,
                    limit=limit,
                )
            if q.get("view") in ("transcript", "export", "thread", "meeting"):
                if not q.get("id"):
                    raise HTTPException(400, "Select a communication")
                if q["view"] == "meeting":
                    return conversations.meeting(conn, principal, q["id"])
                if q["view"] == "thread":
                    return conversations.timeline(
                        conn, principal, q["id"], q.get("direction", "around")
                    )
                return conversations.transcript(
                    conn, principal, q["id"], export=q["view"] == "export"
                )
            if q.get("kind") and (
                q.get("source") != "dialpad" or q["kind"] not in {"call", "chat_message"}
            ):
                raise HTTPException(400, "Invalid Dialpad filter")
            if q.get("source") == "risks":
                return conversations.risks(conn, principal)
            return conversations.find(
                conn,
                principal,
                embedder,
                q.get("q", ""),
                q.get("source") or None,
                limit,
                q.get("id"),
                offset,
                room=q.get("room"),
                files_only=q.get("files") == "1",
                kind=q.get("kind") or None,
                department=q.get("department", "")[:255] or None,
            )

    def summarize_call(request: Request, principal: Principal, body: dict[str, Any]) -> Any:
        from ci_conversations.recaps import summarize
        from ci_email.process import record_usage
        from ci_processing.usage import Meter
        from ci_retrieval import conversations

        ident = str(body.get("id", ""))
        if not retrieval._UUID.fullmatch(ident):
            raise HTTPException(400, "Select a Dialpad call")
        with connector("ci_search") as conn:
            rows = conversations.transcript(conn, principal, ident)["results"]
        if not rows:
            raise HTTPException(404, "Call unavailable")
        row = rows[0]
        if row["summary"] or row["generated_summary"]:
            return {
                "text": row["summary"] or row["generated_summary"],
                "native": bool(row["summary"]),
            }
        from ci_cli import backends
        from ci_processing.policy import screening_gate

        meter = Meter()
        text = summarize(settings, row["segments"], meter)
        if not text or screening_gate(backends.screener(settings, meter).screen(text)):
            raise HTTPException(422, "The generated summary could not be published.")
        redactor = backends.redactor(settings, meter)
        if redactor:
            text = redactor.redact([text]).texts[0]
        encoder = backends.embedder(settings, meter, interactive=True)
        vector = encoder.embed([text])[0]
        with connector("ci_operator") as conn:
            record_usage(conn, meter.drain(), source="dialpad")
            conn.execute(
                """INSERT INTO call_summaries(version_id,summary,embedding,embedding_model)
               VALUES(%s,%s,%s::vector,%s) ON CONFLICT DO NOTHING""",
                (row["version"], text, str(vector), encoder.model),
            )
            conn.commit()
        with connector("ci_search") as conn:
            current = conversations.transcript(conn, principal, ident)["results"]
            if not current or row["version"] != current[0]["version"]:
                raise HTTPException(404, "Call changed or unavailable")
            retrieval._audit(conn, principal, "summarize_call", {"result_ids": [ident]})
            conn.commit()
        return {"text": current[0]["generated_summary"], "native": False}

    def messages(request: Request, principal: Principal, body: dict[str, Any]) -> Any:
        query = (request.query_params.get("q") or "").strip()
        filters = _filters(request)
        with connector("ci_search") as conn:
            if query:
                limit = _int(request, "limit", 25, 1, 25)
                return retrieval.search(conn, principal, query, embedder, filters, limit)
            limit = _int(request, "limit", 50, 1, 100)
            offset = _int(request, "offset", 0, 0, retrieval.MAX_LIST_OFFSET)
            return retrieval.list_email(conn, principal, filters, limit, offset)

    def message(request: Request, principal: Principal, body: dict[str, Any]) -> Any:
        with connector("ci_search") as conn:
            found = retrieval.get_email(conn, principal, request.path_params["id"], 30_000)
        if found is None:
            raise HTTPException(404, "not found in mail you are authorized to see")
        return found

    def attachment(request: Request, principal: Principal, body: dict[str, Any]) -> Any:
        file_id = request.path_params["file_id"].lower()
        if not re.fullmatch(r"[0-9a-f]{64}", file_id):
            raise HTTPException(404, "no such file")
        with connector("ci_search") as conn:
            meta = retrieval.attachment_file(conn, principal, request.path_params["id"], file_id)
        if meta is None:
            raise HTTPException(404, "not found in mail you are authorized to see")
        if originals is None:
            raise HTTPException(404, "original files are not configured")
        data = originals.get(file_id)
        if data is None:
            raise HTTPException(404, "the original file is not stored")
        if len(data) > MAX_FILE_BYTES:
            raise HTTPException(413, "file too large to serve")
        declared = (meta["content_type"] or "").split(";")[0].strip().lower()
        media = declared if declared in PREVIEW_TYPES else "application/octet-stream"
        name = (meta["name"] or "attachment").replace("\r", " ").replace("\n", " ")
        return Response(
            data,
            media_type=media,
            headers={
                "Content-Disposition": f"attachment; filename*=UTF-8''{quote(name)}",
                "Content-Security-Policy": "sandbox; default-src 'none'",
                "X-Content-Type-Options": "nosniff",
                "Cache-Control": "no-store",
            },
        )

    # ----- download links for agents (no sign-in; ci_retrieval.file_links) ------

    def _download_response(data: bytes, name: str, media: str) -> Response:
        clean = (name or "download").replace("\r", " ").replace("\n", " ")
        return Response(
            data,
            media_type=media,
            headers={
                "Content-Disposition": f"attachment; filename*=UTF-8''{quote(clean)}",
                "Content-Security-Policy": "sandbox; default-src 'none'",
                "X-Content-Type-Options": "nosniff",
                "Cache-Control": "no-store",
                "Referrer-Policy": "no-referrer",
            },
        )

    def _download(token: str) -> Response:
        """One file or exported email, for the reader the link was made for, checked
        again now against that reader's grants and limits. Every failure gives the
        same answer, so a link reveals nothing about mail it cannot open."""
        gone = JSONResponse(
            {"error": "This link has expired or cannot be opened. Ask for a new link."}, 404
        )
        if len(token) > 4096:
            return gone
        with connector("ci_search") as conn:
            try:
                link = file_links.verify(token, file_links.key(conn))
            except file_links.LinksUnavailable:
                return gone
            if link is None or link.principal.risk_only:
                log.info("download link refused")
                return gone
            from ci_retrieval import mcp_access

            checked = mcp_access.resolve(
                conn, link.principal, link.principal.mcp_tool or "legacy_link"
            )
            if not checked:
                return gone
            if link.kind == "file":
                if not re.fullmatch(r"[0-9a-f]{64}", link.item):
                    return gone
                meta = retrieval.attachment_file(conn, checked, link.communication_id, link.item)
                email = None
            else:
                meta = None
                email = exports.email_document(conn, checked, link.communication_id)
            retrieval._audit(
                conn,
                link.principal,
                "file_link_download",
                {
                    "result_ids": [link.communication_id],
                    "kind": link.kind,
                    "providers": [meta.get("provider", "email")]
                    if meta
                    else ["email"]
                    if email
                    else [],
                    "found": meta is not None or email is not None,
                },
            )
            conn.commit()
        if link.kind == "email":
            if email is None:
                return gone
            data, media, name = exports.render(email, link.item)
            return _download_response(data, name, media)
        if meta is None or originals is None:
            return gone
        stored = originals.get(link.item)
        if stored is None or len(stored) > MAX_FILE_BYTES:
            return gone
        declared = (meta["content_type"] or "").split(";")[0].strip().lower()
        media = declared if declared in PREVIEW_TYPES else "application/octet-stream"
        return _download_response(stored, meta["name"] or "attachment", media)

    async def download_link(request: Request) -> Response:
        def call() -> Response:
            with activity.recording("link"):  # the link itself is a secret: not recorded
                return _download(request.path_params["token"])

        response: Response = await run_in_threadpool(call)
        return response

    def attachment_preview(request: Request, principal: Principal, body: dict[str, Any]) -> Any:
        """How the console shows a stored file without downloading it (ci_processing.preview):
        native (PDF, image, audio, video; the browser then reads the file itself), text,
        table, document, slides, archive listing, or none with the reason."""
        file_id = request.path_params["file_id"].lower()
        if not re.fullmatch(r"[0-9a-f]{64}", file_id):
            raise HTTPException(404, "no such file")
        with connector("ci_search") as conn:
            meta = retrieval.attachment_file(conn, principal, request.path_params["id"], file_id)
        if meta is None:
            raise HTTPException(404, "not found in mail you are authorized to see")
        if originals is None:
            raise HTTPException(404, "original files are not configured")
        data = originals.get(file_id)
        if data is None:
            raise HTTPException(404, "the original file is not stored")
        info = {"name": meta["name"], "size_bytes": meta["size_bytes"]}
        if len(data) > MAX_FILE_BYTES:
            return info | {"mode": "none", "reason": "The file is too large to preview."}
        return info | preview.build(meta["name"], meta["content_type"], data)

    def _files_query(request: Request) -> dict[str, Any]:
        q = request.query_params
        filters = _filters(request)
        search_in = q.get("match") or "names"
        if search_in not in file_queries.SEARCH_IN:
            raise HTTPException(400, "match must be names or text")
        return {
            "since": filters.since,
            "until": filters.until,
            "q": q.get("q") or None,
            "search_in": search_in,
            "tz": _time_zone(),
        }

    def files(request: Request, principal: Principal, body: dict[str, Any]) -> Any:
        """Files, newest first; with group_by and group (the folder's key, which
        may be empty), the files of one folder."""
        q = request.query_params
        group_by = q.get("group_by") or None
        if group_by is not None and group_by not in file_queries.GROUPS:
            raise HTTPException(400, "unknown grouping")
        group = q.get("group") if group_by is not None else None
        if group_by is not None and group is None:
            raise HTTPException(400, "group is required with group_by")
        with connector("ci_search") as conn:
            try:
                return file_queries.list_files(
                    conn,
                    principal,
                    group_by=group_by,
                    group=group,
                    limit=_int(request, "limit", 50, 1, 100),
                    offset=_int(request, "offset", 0, 0, file_queries.MAX_OFFSET),
                    **_files_query(request),
                )
            except file_queries.FilesUnavailable as exc:
                raise HTTPException(503, str(exc)) from exc

    def file_folders(request: Request, principal: Principal, body: dict[str, Any]) -> Any:
        group_by = request.query_params.get("group_by") or ""
        if group_by not in file_queries.GROUPS:
            raise HTTPException(400, "unknown grouping")
        with connector("ci_search") as conn:
            try:
                return file_queries.file_folders(conn, principal, group_by, **_files_query(request))
            except file_queries.FilesUnavailable as exc:
                raise HTTPException(503, str(exc)) from exc

    def actionable(request: Request, principal: Principal, body: dict[str, Any]) -> Any:
        hours = _float(request.query_params.get("hours"), "hours") or 24
        status = request.query_params.get("status") or "open"
        if status not in retrieval.ACTION_STATUSES:
            raise HTTPException(400, "status must be open, resolved or all")
        with connector("ci_search") as conn:
            return retrieval.list_actionable(
                conn,
                principal,
                person=request.query_params.get("person") or None,
                hours=min(hours, 24 * 31),
                include_risks=True,
                limit=_int(request, "limit", 100, 1, 200),
                status=status,
            )

    # ----- knowledge base (content via ci_search; corrections as ci_operator) --

    def knowledge_list(request: Request, principal: Principal, body: dict[str, Any]) -> Any:
        q = request.query_params
        with connector("ci_search") as conn:
            found = kb.find_knowledge(
                conn,
                principal,
                q.get("q") or None,
                kind=q.get("kind") or None,
                limit=_int(request, "limit", 50, 1, 100),
            )
        if ADMIN_ROLE in principal.roles:  # hidden entries are for the admin who unhides them
            with connector("ci_operator") as conn:
                found["hidden"] = hidden_knowledge(conn)
        return found

    def knowledge_graph(request: Request, principal: Principal, body: dict[str, Any]) -> Any:
        q = request.query_params
        days = q.get("days") or ""
        focus = q.get("focus") or ""
        if focus and not focus.isdigit():
            raise HTTPException(400, "focus must be an entry number")
        with connector("ci_search") as conn:
            return kb.knowledge_graph(
                conn,
                principal,
                kinds=[k for k in (q.get("kinds") or "").split(",") if k] or None,
                focus=int(focus) if focus else None,
                since=datetime.now(UTC) - timedelta(days=_int(request, "days", 365, 1, 3660))
                if days
                else None,
                limit=_int(request, "limit", 80, 2, kb.GRAPH_MAX_NODES),
                min_shared=_int(request, "min_shared", 2, 1, 50),
            )

    def knowledge_merge_many(request: Request, principal: Principal, body: dict[str, Any]) -> Any:
        ids = body.get("ids")
        if not isinstance(ids, list) or not all(isinstance(i, int) for i in ids):
            raise HTTPException(400, "ids must be a list of entry numbers")
        into = body.get("into")
        if not isinstance(into, int):
            raise HTTPException(400, "into must be an entry number")
        with connector("ci_operator") as conn:
            merged = merge_knowledge_many(conn, _actor(principal), ids, into)
            conn.commit()
            return {"merged": merged} | knowledge_entry(conn, into)

    def knowledge_entry_page(request: Request, principal: Principal, body: dict[str, Any]) -> Any:
        entity_id = _int_path(request, "id")
        with connector("ci_search") as conn:
            profile = kb.get_profile(conn, principal, entity_id)
        if profile is None:
            raise HTTPException(404, "not found in mail you are authorized to see")
        with connector("ci_operator") as conn:
            profile["correction"] = knowledge_entry(conn, entity_id)
        return profile

    def knowledge_action(request: Request, principal: Principal, body: dict[str, Any]) -> Any:
        entity_id = _int_path(request, "id")
        action = request.path_params["action"]
        actor = _actor(principal)
        with connector("ci_operator") as conn:
            if action == "merge":
                merge_knowledge(conn, actor, entity_id, int(body.get("into") or 0))
            elif action == "unmerge":
                unmerge_knowledge(conn, actor, entity_id)
            elif action in ("hide", "unhide"):
                hide_knowledge(conn, actor, entity_id, hidden=action == "hide")
            elif action == "rename":
                rename_knowledge(conn, actor, entity_id, str(body.get("name") or "") or None)
            elif action == "detail":
                set_knowledge_detail(conn, actor, entity_id, str(body.get("detail") or "") or None)
            elif action == "reclassify":
                into = reclassify_knowledge(
                    conn, actor, entity_id, str(body.get("kind") or ""), name_key
                )
                conn.commit()
                return knowledge_entry(conn, entity_id) | {"now_counts_as": into}
            else:
                raise HTTPException(404, "unknown action")
            conn.commit()
            return knowledge_entry(conn, entity_id)

    # ----- label check (reviewer ground truth) ------------------------------

    def _authorized_email(principal: Principal, communication_id: str) -> dict[str, Any]:
        with connector("ci_search") as conn:
            email = retrieval.get_email(conn, principal, communication_id, 6_000)
            if email is None:
                raise HTTPException(404, "not found in mail you are authorized to see")
            email["scores"] = conn.execute(
                "SELECT label, probability, decision FROM published_label_scores"
                " WHERE communication_id = %s ORDER BY label",
                (communication_id,),
            ).fetchall()
        return email

    def feedback(request: Request, principal: Principal, body: dict[str, Any]) -> Any:
        communication_id = request.path_params["id"]
        actor = _actor(principal)
        if request.method == "PUT":
            # Saving needs only the authorization check, not the email again.
            with connector("ci_search") as conn:
                from ci_retrieval import shared

                if request.query_params.get("source") in {"teams", "dialpad", "fireflies"}:
                    if not shared.reviewable(conn, principal, communication_id):
                        raise HTTPException(404, "No authorized classification")
                    if not isinstance(body.get("labels"), dict):
                        raise HTTPException(400, "Only label review is supported")
                elif not retrieval._authorized(
                    conn, retrieval.authorize(conn, principal), communication_id
                ):
                    raise HTTPException(404, "not found in mail you are authorized to see")
            email = None
        else:
            email = _authorized_email(principal, communication_id)
        with connector("ci_operator") as conn:
            if request.method == "PUT":
                # One answer, or {"labels": {name: true/false/null}} for several at once
                # (all saved or none).
                many = body.get("labels")
                if isinstance(many, dict):
                    for name, applies in many.items():
                        _save_feedback(
                            conn,
                            communication_id,
                            actor,
                            {"kind": "label", "subject": name, "applies": applies},
                        )
                else:
                    _save_feedback(conn, communication_id, actor, body)
                conn.commit()
            rows = conn.execute(
                "SELECT subject_kind, subject, applies, reason_code FROM label_feedback"
                " WHERE communication_id = %s AND reviewer = %s",
                (communication_id, actor),
            ).fetchall()
        return ({"email": email} if email is not None else {}) | {
            "labels": {r["subject"]: r["applies"] for r in rows if r["subject_kind"] == "label"},
            "action_for": {
                r["subject"]: {"applies": r["applies"], "reason": r["reason_code"]}
                for r in rows
                if r["subject_kind"] == "action_for"
            },
            "reasons": list(ACTION_REASONS),
        }

    def _save_feedback(
        conn: Connection, communication_id: str, actor: str, body: dict[str, Any]
    ) -> None:
        kind = body.get("kind")
        subject = str(body.get("subject") or "").strip().lower()
        if kind == "label" and subject not in LABELS_BY_NAME:
            raise OperatorError("unknown label")
        if kind == "action_for" and not lab.addresses(subject):
            raise OperatorError("give the person's email address")
        if kind not in ("label", "action_for"):
            raise OperatorError("kind must be label or action_for")
        applies = body.get("applies")
        if applies is None:  # clear the judgement
            conn.execute(
                "DELETE FROM label_feedback WHERE communication_id = %s AND subject_kind = %s"
                " AND subject = %s AND reviewer = %s",
                (communication_id, kind, subject, actor),
            )
            return
        reason = body.get("reason") or None
        if reason is not None and reason not in ACTION_REASONS:
            raise OperatorError("unknown reason")
        conn.execute(
            "INSERT INTO label_feedback (communication_id, subject_kind, subject, applies,"
            " reason_code, reviewer) VALUES (%s, %s, %s, %s, %s, %s)"
            " ON CONFLICT (communication_id, subject_kind, subject, reviewer) DO UPDATE"
            " SET applies = EXCLUDED.applies, reason_code = EXCLUDED.reason_code,"
            " updated_at = now()",
            (communication_id, kind, subject, bool(applies), None if applies else reason, actor),
        )

    def review_next(request: Request, principal: Principal, body: dict[str, Any]) -> Any:
        """A not-yet-judged email from the chosen source, picked at random."""
        q = request.query_params
        source = q.get("source") or "recent"
        with connector("ci_search") as conn:
            if source == "actionable":
                items = retrieval.list_actionable(
                    conn,
                    principal,
                    person=q.get("person") or None,
                    hours=24 * 31,
                    include_risks=False,
                    limit=200,
                )["actions"]
            elif source == "risks":
                items = retrieval.list_actionable(
                    conn, principal, hours=24 * 31, include_risks=True, limit=200
                )["risks"]
            elif source == "label":
                items = retrieval.list_email(
                    conn, principal, retrieval.Filters(label=q.get("label") or None), 100
                )["results"]
            else:
                items = retrieval.list_email(conn, principal, retrieval.NO_FILTERS, 100)["results"]
        with connector("ci_operator") as conn:
            done = {
                str(r["communication_id"])
                for r in conn.execute(
                    "SELECT DISTINCT communication_id FROM label_feedback WHERE reviewer = %s",
                    (_actor(principal),),
                ).fetchall()
            }
        left = [i["communication_id"] for i in items if i["communication_id"] not in done]
        return {
            "communication_id": secrets.choice(left) if left else None,
            "remaining": len(left),
            "in_source": len(items),
        }

    def calibration_report(request: Request, principal: Principal, body: dict[str, Any]) -> Any:
        with connector("ci_operator") as conn:
            label_rows = conn.execute(
                "SELECT label, applies, probability, decision FROM ops_label_calibration"
            ).fetchall()
            action_rows = conn.execute(
                "SELECT person, applies, reason_code FROM ops_action_feedback"
            ).fetchall()
        return {
            "labels": calibration.label_report(label_rows),
            "actions": calibration.action_report(action_rows),
            "min_sample": calibration.MIN_SAMPLE,
            "policy_version": POLICY_VERSION,
        }

    # ----- lab ---------------------------------------------------------------

    def _known() -> list[KnownName]:
        with connector("ci_operator") as conn:
            return known_names(conn)

    def _lab_profile(person: list[str]) -> PersonProfile | None:
        if not person:
            return None
        with connector("ci_operator") as conn:
            row = conn.execute(
                "SELECT key, display_name, addresses, role, not_to_confuse FROM action_people"
                " WHERE enabled AND (key = ANY(%s) OR addresses && %s::text[]) ORDER BY key"
                " LIMIT 1",
                (person, person),
            ).fetchone()
        if row is None:
            return None
        return PersonProfile(
            row["key"],
            row["display_name"],
            tuple(row["addresses"]),
            row["role"],
            row["not_to_confuse"],
        )

    def people(request: Request, principal: Principal, body: dict[str, Any]) -> Any:
        with connector("ci_operator") as conn:
            if request.method == "PUT":
                set_person(
                    conn,
                    _actor(principal),
                    str(body.get("key") or ""),
                    display_name=str(body.get("display_name") or ""),
                    addresses=lab.addresses(body.get("addresses")),
                    role=str(body.get("role") or ""),
                    not_to_confuse=str(body.get("not_to_confuse") or ""),
                    enabled=bool(body.get("enabled", True)),
                )
                conn.commit()
            return {"people": list_people(conn)}

    def policies(request: Request, principal: Principal, body: dict[str, Any]) -> Any:
        from ci_admin import permissions

        with connector("ci_operator") as conn:
            if request.method == "POST":
                permissions.save(conn, principal, body)
                conn.commit()
            return permissions.inventory(conn)

    def reader_limits(request: Request, principal: Principal, body: dict[str, Any]) -> Any:
        with connector("ci_operator") as conn:
            if request.method == "POST":
                limit_reader(
                    conn,
                    str(body.get("reader") or ""),
                    str(body.get("kind") or ""),
                    str(body.get("value") or ""),
                    _actor(principal),
                    reason=body.get("reason"),
                    revoke=body.get("action") == "remove",
                )
                conn.commit()
            return {"reader_limits": list_reader_limits(conn)}

    def mail_rules(request: Request, principal: Principal, body: dict[str, Any]) -> Any:
        """Rules that keep matching emails out of risks and action items, or
        unprocessed (migration 0030)."""
        with connector("ci_operator") as conn:
            applied = None
            if request.method == "POST":
                if body.get("action") == "remove":
                    applied = remove_mail_rule(conn, str(body.get("id") or ""), _actor(principal))
                else:
                    applied = add_mail_rule(
                        conn,
                        str(body.get("subject") or ""),
                        str(body.get("effect") or "quiet"),
                        _actor(principal),
                        sender=str(body.get("sender") or "") or None,
                        note=str(body.get("note") or "") or None,
                    )
                conn.commit()
            return {"mail_rules": list_mail_rules(conn), "applied": applied}

    def risk_fields(request: Request, principal: Principal, body: dict[str, Any]) -> Any:
        """Which fields of each risk email a risk-only reader is shown (migration 0029)."""
        with connector("ci_operator") as conn:
            if request.method == "POST":
                fields = body.get("fields")
                if fields is not None and not (
                    isinstance(fields, list) and all(isinstance(f, str) for f in fields)
                ):
                    raise OperatorError("fields must be a list of field names")
                set_risk_fields(conn, str(body.get("reader") or ""), fields, _actor(principal))
                conn.commit()
            return {"risk_fields": list_risk_fields(conn), "choices": list(RISK_FIELDS)}

    def activity_log(request: Request, principal: Principal, body: dict[str, Any]) -> Any:
        """The activity log (console admins only): every retrieval call, by anyone,
        from an AI platform, the console or a link, newest first. Who, when, the
        action, how much came back and, for calls made since migration 0044, what
        was asked. Reading the log is not itself a retrieval call."""
        q = request.query_params
        source = q.get("source") or None
        if source not in (None, "unknown", *activity.SOURCES):
            raise HTTPException(400, "source must be mcp, console, link or unknown")
        first, last = _day(request, "from"), _day(request, "to")
        offset = _int(request, "offset", 0, 0, 100_000)
        with connector("ci_operator") as conn:
            if not activity.readable(conn):
                return {"ready": False, "events": [], "has_more": False}
            data = activity.events(
                conn,
                person=q.get("person") or None,
                action=q.get("action") or None,
                source=source,
                provider=q.get("provider") or None,
                since=first,
                until=last + timedelta(days=1) if last else None,
                words=(q.get("q") or "").strip() or None,
                limit=_int(request, "limit", 50, 1, 200),
                offset=offset,
            )
            if offset == 0:
                data["people"] = activity.people(conn)
                data["actions"] = activity.actions(conn)
        return data | {"ready": True, "request_days": settings.audit_request_days}

    def activity_emails(request: Request, principal: Principal, body: dict[str, Any]) -> Any:
        """The emails one logged call returned, as far as the admin asking may read
        them (their own grants and reader limits, through the usual retrieval)."""
        try:
            event_id = int(request.path_params["id"])
        except ValueError as exc:
            raise HTTPException(404, "no such entry") from exc
        with connector("ci_operator") as conn:
            ids = activity.event_email_ids(conn, event_id) if activity.readable(conn) else None
        if ids is None:
            raise HTTPException(404, "no such entry")
        with connector("ci_search") as conn:
            from ci_retrieval import conversations

            other = conversations.activity_items(conn, principal, ids)
            items = retrieval.list_by_ids(conn, principal, ids[:100])
        return {
            "returned": len(ids),
            "listed": min(len(ids), 100),
            "emails": items,
            "conversations": other,
        }

    def direct_grants(request: Request, principal: Principal, body: dict[str, Any]) -> Any:
        """Reading access given to one person in the database (``ci grant add``)
        instead of by an Entra app role: it reads every enrolled mailbox and is in
        no Entra list, so the People page shows it here."""
        with connector("ci_operator") as conn:
            if request.method == "POST":
                if body.get("action") != "remove":
                    raise OperatorError("action must be remove")
                revoke_direct_grant(conn, str(body.get("id") or ""), _actor(principal))
                conn.commit()
            return {"direct_grants": activity.direct_grants(conn)}

    def access_log(request: Request, principal: Principal, body: dict[str, Any]) -> Any:
        """Records an app role change the People page just made in Entra (with the
        admin's own Graph token). Entra's audit log is the authoritative record;
        this keeps it in the console's history next to the other changes."""
        action, role_name = body.get("action"), body.get("role")
        person = str(body.get("person") or "")
        if action not in ("grant", "remove") or role_name not in ACCESS_ROLES:
            raise OperatorError(
                "action must be grant or remove, role console, search, files or risks"
            )
        if not re.fullmatch(r"[^@\s]{1,64}@[a-z0-9.-]{3,190}", person.lower()):
            raise OperatorError("person must be a sign-in address")
        with connector("ci_operator") as conn:
            audit(
                conn,
                _actor(principal),
                f"access_{action}",
                "app_role",
                ACCESS_ROLES[role_name],
                {"person": person.lower(), "via": "console_people_page"},
            )
            conn.commit()
        return {"ok": True}

    def lab_classify(request: Request, principal: Principal, body: dict[str, Any]) -> Any:
        item = lab.pasted_input(body)
        person = lab.addresses(body.get("person"))
        received_by = lab.addresses(body.get("received_by")) or person
        result = lab.run(
            lab_now(),
            item,
            person,
            received_by=received_by,
            profile=_lab_profile(person),
            known=_known(),
            full_body=str(body.get("body") or ""),
        )
        _audit_lab(principal, "lab_classify", {"input_sha256": result["input_sha256"]})
        return result

    def lab_reclassify(request: Request, principal: Principal, body: dict[str, Any]) -> Any:
        communication_id = str(body.get("communication_id") or "")
        with connector("ci_search") as conn:
            email = retrieval.get_email(conn, principal, communication_id, 30_000)
        if email is None:
            raise HTTPException(404, "not found in mail you are authorized to see")
        person = lab.addresses(body.get("person"))
        sender = next(
            (p["email_normalized"] for p in email["participants"] if p["role"] == "from"), ""
        )
        result = lab.run(
            lab_now(),
            lab.stored_input(email),
            person,
            received_by=[email["mailbox"]],
            direction="out" if sender == email["mailbox"] else "in",
            profile=_lab_profile(person),
            known=_known(),
            full_body=next((t["text"] for t in email["text"] if t["source"] == "body"), ""),
            has_real_attachment=bool(email["attachments"]),
        )
        result["stored"] = {
            "labels": email["labels"],
            "uncertain_labels": email["uncertain_labels"],
            "summary_ai": email["summary_ai"],
            "action_ai": email["action_ai"],
            "action_for_ai": email["action_for_ai"],
            "risk_ai": email["risk_ai"],
            "properties_ai": email["properties_ai"],
            "entities_ai": email["entities_ai"],
        }
        result["changed_labels"] = sorted(set(email["labels"]) ^ set(result["yes_labels"]))
        _audit_lab(principal, "lab_reclassify", {"result_ids": [communication_id]})
        return result

    def _audit_lab(principal: Principal, action: str, details: dict[str, Any]) -> None:
        with connector("ci_operator") as conn:
            audit(conn, principal.oid, action, None, None, details, actor_type="user")
            conn.commit()
            # The lab's paid calls count on the cost page too (every model used).
            for built in list(_lab_cache.values()):
                if built.meter is None:
                    continue
                try:
                    with conn.transaction():
                        record_usage(conn, built.meter.drain(), source="lab")
                except psycopg.Error as exc:  # e.g. before migration 0013
                    log.warning("lab usage not recorded: %s", type(exc).__name__)

    # ----- costs --------------------------------------------------------------

    def cost_page(request: Request, principal: Principal, body: dict[str, Any]) -> Any:
        refresh = request.query_params.get("refresh") == "1"
        billed = (
            cost_client.costs(refresh=refresh)
            if cost_client is not None
            else {"available": False, "error": "not_configured"}
        )
        with connector("ci_operator") as conn:
            time_zone = ops.read_schedule(conn).time_zone
            try:
                with conn.transaction():
                    metered = costs.metered(conn, time_zone)
                    price_list = costs.prices(conn)
            except psycopg.errors.UndefinedTable:
                metered, price_list = {"available": False, "error": "migration_0013"}, []
        return {
            "billed": billed,
            "metered": metered,
            "prices": price_list,
            "time_zone": time_zone,
            "resource_group": settings.azure_resource_group,
        }

    def model_page(request: Request, principal: Principal, body: dict[str, Any]) -> Any:
        with connector("ci_operator") as conn:
            if request.method == "PUT":
                try:
                    _switch_model(conn, principal, body)
                except psycopg.errors.UndefinedColumn as exc:
                    raise OperatorError("apply database migration 0014 first") from exc
            schedule = ops.read_schedule(conn)
            try:
                with conn.transaction():
                    prices = models.model_prices(conn)
                    usage = models.usage_by_model(conn, schedule.time_zone)
                    defaults = {p["key"]: p for p in costs.prices(conn)}
            except psycopg.errors.UndefinedTable:
                return {"available": False, "error": "migration_0014"}
        listed = (
            deployment_lister.deployments(refresh=request.query_params.get("refresh") == "1")
            if deployment_lister is not None
            else {"available": False, "error": "not_configured"}
        )
        chat_in, chat_out = defaults.get("openai_chat_input"), defaults.get("openai_chat_output")
        return {
            "available": True,
            "current": schedule.chat_deployment or settings.azure_openai_chat_deployment,
            "chosen_in_console": schedule.chat_deployment is not None,
            "app_setting": settings.azure_openai_chat_deployment,
            "deployments": listed,
            "prices": prices,
            "default_price": {
                "input_usd_per_1m": chat_in["usd"] * 1_000_000 / chat_in["per_units"]
                if chat_in
                else None,
                "output_usd_per_1m": chat_out["usd"] * 1_000_000 / chat_out["per_units"]
                if chat_out
                else None,
            },
            "suggested_prices": {k: list(v) for k, v in models.SUGGESTED_PRICES.items()},
            "usage": usage,
        }

    def _switch_model(conn: Connection, principal: Principal, body: dict[str, Any]) -> None:
        """Switch only to a listed chat deployment that classifies a synthetic test email."""
        name = str(body.get("deployment") or "").strip() or None
        if name is not None and not ops.DEPLOYMENT_NAME.match(name):
            raise OperatorError("a deployment name is letters, digits, '.', '_' or '-'")
        listed = deployment_lister.deployments() if deployment_lister is not None else None
        if name is not None and listed and listed.get("available"):
            known = {d["deployment"] for d in listed["deployments"]}
            if name not in known:
                raise OperatorError(f"{name} is not a chat deployment on the Azure OpenAI account")
        models.try_model(classifier_for(name))
        ops.update_schedule(conn, _actor(principal), chat_deployment=name)
        conn.commit()

    def model_price(request: Request, principal: Principal, body: dict[str, Any]) -> Any:
        with connector("ci_operator") as conn:
            prices = models.set_model_price(
                conn, _actor(principal), request.path_params["deployment"], body
            )
            conn.commit()
            return {"prices": prices}

    def cost_prices(request: Request, principal: Principal, body: dict[str, Any]) -> Any:
        with connector("ci_operator") as conn:
            updated = costs.update_prices(conn, _actor(principal), body)
            conn.commit()
            return {"prices": updated}

    # ----- risk analysis, label review and reports ---------------------------

    def _time_zone() -> str:
        with connector("ci_operator") as conn:
            return ops.read_schedule(conn).time_zone

    def risks(request: Request, principal: Principal, body: dict[str, Any]) -> Any:
        q = request.query_params
        with connector("ci_search") as conn:
            found = report_queries.risk_overview(
                conn,
                principal,
                days=_int(request, "days", 30, 1, 366),
                mailbox=(q.get("mailbox") or "").strip().lower() or None,
                category=q.get("category") or None,
                property=(q.get("property") or "").strip() or None,
                impact=q.get("impact") or None,
                likelihood=q.get("likelihood") or None,
                tz=_time_zone(),
            )
        # The feed is the newest risk emails (at most 200); the page shows some and
        # asks for the rest on "Show More". Counts and charts cover every risk email.
        items = found["items"]
        return found | {
            "items": items[: _int(request, "items", 200, 0, 200)],
            "items_total": len(items),
        }

    def _report(principal: Principal, body: dict[str, Any], limit: int, action: str) -> Any:
        req = reports.parse(body)
        tz = _time_zone()
        data = reports.run(
            req,
            principal,
            search_conn=lambda: connector("ci_search"),
            operator_conn=lambda: connector("ci_operator"),
            tz_name=tz,
            limit=limit,
            action=action,
        )
        return req, tz, data

    def report_preview(request: Request, principal: Principal, body: dict[str, Any]) -> Any:
        _, tz, data = _report(principal, body, reports.PREVIEW_ROWS, "report_preview")
        return data | {"time_zone": tz}

    def report_export(request: Request, principal: Principal, body: dict[str, Any]) -> Any:
        fmt = body.get("format")
        if fmt not in reports.FORMATS:
            raise OperatorError("format must be csv or xlsx")
        req, tz, data = _report(principal, body, report_queries.MAX_ROWS, "report_export")
        header, rows = reports.table(data, tz)
        name = reports.file_name(req, fmt, datetime.now(UTC).date())
        content = (
            reports.to_csv(header, rows)
            if fmt == "csv"
            else reports.to_xlsx(header, rows, req.dataset.replace("_", " ").title())
        )
        media = (
            "text/csv; charset=utf-8"
            if fmt == "csv"
            else "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        )
        return Response(
            content,
            media_type=media,
            headers={
                "Content-Disposition": f"attachment; filename*=UTF-8''{quote(name)}",
                "Content-Security-Policy": "sandbox; default-src 'none'",
                "X-Content-Type-Options": "nosniff",
                "Cache-Control": "no-store",
                "X-Report-Rows": str(len(rows)),
                "X-Report-Total": str(data["total"]),
            },
        )

    # ----- public ------------------------------------------------------------

    async def config(request: Request) -> Response:
        """What the SPA needs to sign in. Public on purpose: ids, not secrets."""
        return _json(
            {
                "tenant_id": tenant,
                "client_id": settings.admin_spa_client_id,
                "scope": verifier.scope_uri,
                "environment": settings.deployment_environment.value,
                # The search API registration whose app roles the People page manages.
                "api_client_id": settings.search_api_client_id,
            }
        )

    def labels(request: Request, principal: Principal, body: dict[str, Any]) -> Any:
        return {
            "labels": [lb.__dict__ | {"title": reports.label_title(lb.name)} for lb in LABELS],
            "policy_version": POLICY_VERSION,
        }

    def connections_page(request: Request, principal: Principal, body: dict[str, Any]) -> Any:
        return connections.connection_settings(settings, tenant)

    async def page(request: Request) -> Response:
        # The page itself is never cached (SecurityHeaders: no-store); it names the
        # script and stylesheet with a version, so a deploy is picked up at once.
        return Response(index_html, media_type="text/html")

    def asset(name: str, media_type: str) -> Callable[[Request], Awaitable[Response]]:
        async def serve(request: Request) -> Response:
            # The versioned URL never changes content: the browser may keep it for a
            # year. Any other URL for the file is checked with the server each time.
            current = request.query_params.get("v") == asset_versions[name]
            cache = "public, max-age=31536000, immutable" if current else "no-cache"
            return FileResponse(
                STATIC / name, media_type=media_type, headers={"Cache-Control": cache}
            )

        return serve

    async def health(request: Request) -> Response:
        return _json({"ok": True})

    routes = [
        Route("/", page),
        Route("/index.html", page),
        Route("/app.js", asset("app.js", "text/javascript")),
        Route("/app.css", asset("app.css", "text/css")),
        Route("/config.json", config),
        Route("/healthz", health),
        Route("/api/me", endpoint(me, (*CONSOLE, "Communications.Reader.Scoped"))),
        Route("/api/console-pages", endpoint(person_pages), methods=["GET", "POST"]),
        Route("/api/overview", endpoint(overview, CONSOLE, "overview", "pipeline")),
        Route("/api/labels", endpoint(labels, READER_PAGE)),
        Route("/api/connections", endpoint(connections_page, CONSOLE, "connections")),
        Route("/api/runs", endpoint(runs)),
        Route("/api/runs/capture", endpoint(run_now), methods=["POST"]),
        Route("/api/source-schedules", endpoint(source_schedules), methods=["GET", "PUT"]),
        Route("/api/schedule", endpoint(schedule), methods=["GET", "PUT"]),
        Route("/api/mode", endpoint(mode), methods=["GET", "PUT"]),
        Route("/api/mailboxes", endpoint(mailboxes)),
        Route("/api/mailboxes/{action}", endpoint(mailbox_action), methods=["POST"]),
        Route("/api/unpublished", endpoint(unpublished)),
        Route("/api/requeue-failed", endpoint(requeue), methods=["POST"]),
        Route(
            "/api/conversations",
            endpoint(conversation_search, (*CONSOLE, "Communications.Reader.Scoped")),
        ),
        Route(
            "/api/conversations/summary",
            endpoint(summarize_call, (*CONSOLE, "Communications.Reader.Scoped")),
            methods=["POST"],
        ),
        Route("/api/photos", endpoint(photos, READER_PAGE), methods=["POST"]),
        Route("/api/messages", endpoint(messages, CONSOLE)),
        Route("/api/messages/{id}", endpoint(message, READER_PAGE)),
        Route("/api/messages/{id}/files/{file_id}", endpoint(attachment, READER_PAGE)),
        Route(
            "/api/messages/{id}/files/{file_id}/preview",
            endpoint(attachment_preview, READER_PAGE),
        ),
        Route("/api/actionable", endpoint(actionable, CONSOLE, "actionable")),
        Route("/api/files", endpoint(files, CONSOLE, "files")),
        Route("/api/files/folders", endpoint(file_folders, CONSOLE, "files")),
        Route("/api/feedback/{id}", endpoint(feedback), methods=["GET", "PUT"]),
        Route("/api/knowledge", endpoint(knowledge_list, CONSOLE, "knowledge")),
        Route("/api/knowledge/graph", endpoint(knowledge_graph, CONSOLE, "knowledge")),
        Route("/api/knowledge/merge", endpoint(knowledge_merge_many), methods=["POST"]),
        Route("/api/knowledge/{id}", endpoint(knowledge_entry_page, CONSOLE, "knowledge")),
        Route("/api/knowledge/{id}/{action}", endpoint(knowledge_action), methods=["POST"]),
        Route("/api/review/next", endpoint(review_next)),
        Route("/api/reader-policies", endpoint(policies), methods=["GET", "POST"]),
        Route("/api/people", endpoint(people), methods=["GET", "PUT"]),
        Route("/api/reader-limits", endpoint(reader_limits), methods=["GET", "POST"]),
        Route("/api/risk-fields", endpoint(risk_fields), methods=["GET", "POST"]),
        Route("/api/mail-rules", endpoint(mail_rules), methods=["GET", "POST"]),
        Route("/api/activity", endpoint(activity_log)),
        Route("/api/activity/{id}", endpoint(activity_emails)),
        Route("/api/direct-grants", endpoint(direct_grants), methods=["GET", "POST"]),
        Route("/api/access-log", endpoint(access_log), methods=["POST"]),
        Route("/api/calibration", endpoint(calibration_report)),
        Route("/api/lab/classify", endpoint(lab_classify), methods=["POST"]),
        Route("/api/lab/reclassify", endpoint(lab_reclassify), methods=["POST"]),
        Route("/api/risks", endpoint(risks, CONSOLE, "risks")),
        Route("/api/costs", endpoint(cost_page)),
        Route("/api/costs/prices", endpoint(cost_prices), methods=["PUT"]),
        Route("/api/models", endpoint(model_page), methods=["GET", "PUT"]),
        Route("/api/models/{deployment}/price", endpoint(model_price), methods=["PUT"]),
        Route(
            "/api/reports/preview", endpoint(report_preview, CONSOLE, "reports"), methods=["POST"]
        ),
        Route("/api/reports/export", endpoint(report_export, CONSOLE, "reports"), methods=["POST"]),
        *(Route(f"/{name}", page) for name in PAGES),
        Route("/read/{id}", page),  # the read-only email page MCP results link to
        # Agent download links: no sign-in, a signed short-lived link (ci_retrieval.file_links).
        Route("/dl/{token}", download_link),
        Mount("/", StaticFiles(directory=STATIC, html=True)),
    ]
    return Starlette(
        routes=routes,
        middleware=[
            Middleware(RequestTiming),
            Middleware(SecurityHeaders),
            # Text (the page, script, stylesheet and API replies) is sent compressed.
            # Stored files are not: PDFs and office files are already compressed.
            Middleware(
                GZipMiddleware,
                minimum_size=1000,
                compresslevel=6,
                exclude_content_types=(*DEFAULT_EXCLUDED_CONTENT_TYPES, *NO_GZIP_TYPES),
            ),
        ],
    )
