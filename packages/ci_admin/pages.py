"""Which optional console pages each person may open (migration 0059).

Communications and search belong to everyone who can sign in to the console. The
pages below can be turned off per person. Nobody has a row until an admin saves
one, and without a row every read-only page opens. Console admins always have
every page, so callers skip this check for them.
"""

from typing import Any
from uuid import UUID

from ci_core.db import Connection
from ci_core.operator import OperatorError, audit

# Key (the page's path) and the name shown to admins. Same keys as migration 0059.
PAGES = {
    "files": "Files",
    "actionable": "Action items",
    "risks": "Risks",
    "knowledge": "Knowledge",
    "reports": "Reports",
    "overview": "Overview",
    "pipeline": "Email processing",
    "messages": "Email archive",
    "connections": "Connections",
}


def _ready(conn: Connection) -> bool:
    row = conn.execute("SELECT to_regclass('ci.console_pages') IS NOT NULL AS ready").fetchone()
    return bool(row and row["ready"])


def allowed(conn: Connection, oid: str) -> list[str]:
    """The optional pages this person may open; all of them until some are chosen."""
    row = (
        conn.execute("SELECT pages FROM console_pages WHERE oid = %s", (oid.lower(),)).fetchone()
        if _ready(conn)
        else None
    )
    return [p for p in PAGES if row is None or p in row["pages"]]


def inventory(conn: Connection) -> dict[str, Any]:
    rows = conn.execute("SELECT oid, pages FROM console_pages").fetchall() if _ready(conn) else []
    return {"choices": PAGES, "people": {r["oid"]: r["pages"] for r in rows}}


def save(conn: Connection, actor: str, oid: Any, pages: Any) -> None:
    """Sets one person's pages. ``pages`` None removes the choice (every page)."""
    try:
        who = str(UUID(str(oid)))
    except ValueError as exc:
        raise OperatorError("Select a person") from exc
    if pages is None:
        conn.execute("DELETE FROM console_pages WHERE oid = %s", (who,))
        audit(conn, actor, "console_pages_clear", "console_pages", who, {})
        return
    if not isinstance(pages, list) or any(p not in PAGES for p in pages):
        raise OperatorError("Choose from the listed pages")
    chosen = [p for p in PAGES if p in pages]
    conn.execute(
        "INSERT INTO console_pages (oid, pages, updated_by) VALUES (%s, %s, %s)"
        " ON CONFLICT (oid) DO UPDATE SET pages = EXCLUDED.pages,"
        " updated_by = EXCLUDED.updated_by, updated_at = now()",
        (who, chosen, actor),
    )
    audit(conn, actor, "console_pages_set", "console_pages", who, {"pages": chosen})
