"""Reader groups are maintained here. Their members are Entra object IDs."""

import json
import re
from typing import Any, Literal
from uuid import UUID

from psycopg import sql
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from ci_core.db import Connection
from ci_core.operator import audit
from ci_retrieval.identity import Principal
from ci_retrieval.mcp_access import TOOLS


class Grant(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source: Literal["email", "teams", "dialpad", "fireflies"]
    mode: Literal["own", "among", "any", "account", "all", "risks", "signals", "thread"] = "among"
    values: list[str] = Field(default_factory=list, max_length=250)

    @model_validator(mode="after")
    def check(self) -> Grant:
        if self.mode == "signals" and self.source not in {"teams", "dialpad", "fireflies"}:
            raise ValueError("Project signals are available only for Teams, Dialpad and Fireflies")
        if bool(self.values) != (self.mode in {"among", "any", "account", "thread"}):
            raise ValueError("Select the people or accounts for this grant")
        self.values = sorted({v.strip().lower() for v in self.values})
        for value in self.values:
            if self.mode == "thread" or (self.mode == "account" and self.source != "email"):
                if str(UUID(value)) != value:
                    raise ValueError("Select a known account")
            elif not re.fullmatch(r"[^\s@,*]+@[^\s@,*]+", value):
                raise ValueError("Use exact email addresses")
        return self


class Policy(BaseModel):
    model_config = ConfigDict(extra="forbid")
    policy_key: str
    name: str = Field(min_length=1, max_length=120)
    members: list[UUID] = Field(max_length=500)
    grants: list[Grant] = Field(max_length=100)
    revision: int = Field(ge=0)
    channel: Literal["reader", "mcp"] = "reader"
    tools: list[str] = Field(default_factory=list, max_length=len(TOOLS))

    @model_validator(mode="after")
    def validate_channel(self) -> Policy:
        if set(self.tools) - TOOLS.keys():
            raise ValueError("Invalid tool")
        if self.channel == "reader" and (
            self.tools or any(g.mode == "thread" for g in self.grants)
        ):
            raise ValueError("Use the MCP editor")
        return self


def save(conn: Connection, actor: Principal, data: dict[str, Any]) -> None:
    try:
        policy = Policy.model_validate(data)
        kind, key = policy.policy_key.split(":", 1)
        if kind not in {"person", "group"} or str(UUID(key)) != key:
            raise ValueError
    except (ValidationError, ValueError) as exc:
        raise ValueError("Invalid policy. Check the source, members and exact addresses.") from exc
    members = sorted({str(v) for v in policy.members})
    if kind == "person" and members != [key]:
        raise ValueError("Select exactly one reader")
    mcp = policy.channel == "mcp"
    table = sql.Identifier("mcp_policies" if mcp else "reader_policies")
    # Serialize updates including insert-vs-insert, and reject stale previews.
    conn.execute("SELECT pg_advisory_xact_lock(745001)")
    old = conn.execute(
        sql.SQL("SELECT revision,members FROM {} WHERE policy_key=%s").format(table),
        (policy.policy_key,),
    ).fetchone()
    if (old["revision"] if old else 0) != policy.revision:
        raise ValueError("Access changed. Refresh before saving.")
    if actor.oid.lower() in members or (old and actor.oid.lower() in old["members"]):
        raise ValueError("Another administrator must change your access")
    for grant in policy.grants:
        if grant.mode == "account" and grant.source != "email":
            count = conn.execute(
                "SELECT s.id FROM source_scopes s JOIN source_connections c"
                " ON s.connection_id=c.id WHERE c.provider=%s AND s.id=ANY(%s::uuid[])",
                (grant.source, grant.values),
            ).fetchall()
            if len(count) != len(grant.values):
                raise ValueError("Account and source must match")
    conn.execute(
        sql.SQL("INSERT INTO {} SELECT unnest(%s::text[]) ON CONFLICT DO NOTHING").format(
            sql.Identifier("managed_mcp_readers" if mcp else "managed_readers")
        ),
        (members,),
    )
    values: list[Any] = [
        policy.policy_key,
        policy.name,
        members,
        json.dumps([g.model_dump() for g in policy.grants]),
        actor.oid,
    ]
    if mcp:
        values.append(sorted(set(policy.tools)))
    conn.execute(
        sql.SQL("""INSERT INTO {table}(policy_key,name,members,grants,updated_by{tools})
        VALUES (%s,%s,%s,%s,%s{param}) ON CONFLICT(policy_key) DO UPDATE SET
        name=excluded.name,members=excluded.members,grants=excluded.grants,
        revision={table}.revision+1,updated_at=now(),updated_by=excluded.updated_by{update}""").format(
            table=table,
            tools=sql.SQL(",tools" if mcp else ""),
            param=sql.SQL(",%s" if mcp else ""),
            update=sql.SQL(",tools=excluded.tools" if mcp else ""),
        ),
        values,
    )
    audit(
        conn,
        actor.oid,
        "mcp_policy_saved" if mcp else "reader_policy_saved",
        "mcp_policy" if mcp else "reader_policy",
        policy.policy_key,
        {
            "tools": policy.tools,
            "revision": policy.revision + 1,
            "members": len(members),
            "rules": len(policy.grants),
        },
    )


def inventory(conn: Connection) -> dict[str, Any]:
    return {
        "tools": TOOLS,
        "managed": [r["oid"] for r in conn.execute("SELECT oid FROM managed_readers").fetchall()],
        "mcp_policies": conn.execute("SELECT * FROM mcp_policies ORDER BY name").fetchall(),
        "managed_mcp": [
            row["oid"] for row in conn.execute("SELECT oid FROM managed_mcp_readers").fetchall()
        ],
        "health": conn.execute(
            "SELECT * FROM ops_conversation_coverage ORDER BY provider, stream"
        ).fetchall(),
        "policies": conn.execute("SELECT * FROM reader_policies ORDER BY name").fetchall(),
        "scopes": conn.execute("""SELECT sc.provider AS source,s.id::text,s.display_label,
          s.scope_kind,s.native_scope_id FROM source_scopes s JOIN source_connections sc
          ON sc.id=s.connection_id WHERE sc.provider<>'email'
          ORDER BY s.display_label""").fetchall(),
    }
