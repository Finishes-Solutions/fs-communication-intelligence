"""An MCP call gets an independent, per-tool ceiling on the reader's ordinary rights."""

import json
from dataclasses import replace

from ci_core.db import Connection, required
from ci_retrieval.identity import Principal

TOOLS = {
    "search_communications": "Search chats, calls and meetings",
    "conversation_risks": "List risks from every source",
    "list_project_signals": "Read live Relay signals",
    "search_email": "Search mail and indexed attachment text",
    "list_email": "List mail",
    "get_email": "Read an email and its indexed text",
    "get_thread": "Read email threads, chats, calls and meetings",
    "list_actionable": "List actions and risks",
    "email_stats": "Read statistics",
    "risk_overview": "Read risk reports",
    "find_knowledge": "Search knowledge",
    "get_profile": "Read knowledge profiles",
    "find_files": "Find files",
    "get_attachment": "Read extracted attachment text",
    "get_file_links": "List signed-in file links",
    "export_email": "Export an email as a document",
    "get_file": "Download original files and transcripts",
    "get_download_links": "Create temporary download links",
}


def resolve(conn: Connection, reader: Principal, tool: str) -> Principal | None:
    rules = required(
        conn.execute("SELECT ci.mcp_policy(%s,%s) AS rules", (reader.oid.lower(), tool)).fetchone()
    )["rules"]
    if rules == []:
        return None
    return replace(
        reader, mcp_tool=tool, mcp_rules=json.dumps(rules) if rules is not None else None
    )
