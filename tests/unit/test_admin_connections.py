"""The console's Connections page: the values each AI platform needs, no secrets."""

from ci_admin.connections import connection_settings
from ci_core.settings import Settings

TENANT = "11111111-1111-1111-1111-111111111111"


def settings(**overrides: object) -> Settings:
    return Settings(
        deployment_environment="development",
        attachment_unsupported_policy="publish_partial",
        search_api_app_id_uri="api://22222222-2222-2222-2222-222222222222",
        **overrides,  # type: ignore[arg-type]
    )


def test_values_come_from_settings() -> None:
    page = connection_settings(
        settings(
            search_public_url="https://srch.example.net/",
            mcp_client_id_claude="claude-id",
            mcp_client_id_chatgpt="chatgpt-id",
            mcp_client_id_copilot="copilot-id",
        ),
        TENANT,
    )
    assert page["mcp_url"] == "https://srch.example.net/mcp"
    assert page["authorization_url"] == (
        f"https://login.microsoftonline.com/{TENANT}/oauth2/v2.0/authorize"
    )
    assert page["token_url"] == f"https://login.microsoftonline.com/{TENANT}/oauth2/v2.0/token"
    assert page["scope"] == (
        "api://22222222-2222-2222-2222-222222222222/Communications.Search offline_access"
    )
    assert page["resource"] == "api://22222222-2222-2222-2222-222222222222"
    assert [(c["key"], c["client_id"]) for c in page["clients"]] == [
        ("claude", "claude-id"),
        ("chatgpt", "chatgpt-id"),
        ("copilot", "copilot-id"),
    ]
    assert page["missing"] == []
    assert page["quick_connect"] is False
    assert not any("secret" in k for k in page) and not any(
        "secret" in k for c in page["clients"] for k in c
    )


def test_unset_values_are_listed_as_missing() -> None:
    page = connection_settings(settings(mcp_client_id_claude="claude-id"), TENANT)
    assert page["mcp_url"] is None
    assert page["missing"] == [
        "SEARCH_PUBLIC_URL",
        "MCP_CLIENT_ID_CHATGPT",
        "MCP_CLIENT_ID_COPILOT",
    ]


def test_quick_connect_follows_the_broker_setting() -> None:
    page = connection_settings(settings(mcp_broker_client_id="broker-id"), TENANT)
    assert page["quick_connect"] is True


def test_every_sidebar_page_is_served_and_the_platform_logos_exist() -> None:
    """A page in the console's sidebar must also be a server path, or reloading it
    (or opening a link to it) shows Not Found, as /connections did."""
    import re

    from ci_admin.api import PAGES, STATIC

    app = (STATIC / "app.js").read_text()
    nav = app[app.index("const NAV_ALL = [") : app.index("];", app.index("const NAV_ALL = ["))]
    # Menu items now also point to source-specific views of /conversations.
    # Check the actual paths, query strings and admin flags regardless of spacing.
    entries = re.findall(
        r'\["([a-z]+)(?:\?source=([a-z]+))?",\s*"[^"]+",\s*"[a-z]+"(?:,\s*(true))?\]',
        nav,
    )
    keys = {key for key, _, _ in entries}
    assert "connections" in keys and len(keys) >= 10
    assert keys <= set(PAGES)
    assert {source for path, source, _ in entries if path == "conversations"} == {
        "",
        "email",
        "teams",
        "dialpad",
        "fireflies",
    }
    groups = nav.split("null,")
    intelligence = {"search", "files", "actionable", "risks", "knowledge", "reports", "review"}
    assert set(re.findall(r'\["([a-z]+)"', groups[1])) == intelligence
    assert '["search","Search"' in groups[1]
    assert '["activity"' in groups[2]
    assert set(re.findall(r'\["([a-z]+)"', groups[3])) == {
        "pipeline",
        "messages",
        "mailboxes",
        "unpublished",
    }
    admin_only = {key for key, _, admin in entries if admin}
    assert admin_only == {
        "schedule",
        "costs",
        "mailboxes",
        "unpublished",
        "review",
        "lab",
        "people",
        "activity",
    }
    for name in ("claude", "chatgpt"):
        logo = (STATIC / "logos" / f"{name}.svg").read_text()
        assert logo.startswith("<svg") and "<script" not in logo
    copilot = (STATIC / "logos" / "copilot-studio.png").read_bytes()
    assert copilot.startswith(b"\x89PNG\r\n\x1a\n") and len(copilot) < 50_000
    for logo in re.findall(r'"(/logos/[a-z-]+\.(?:svg|png))"', app):
        assert (STATIC / logo.lstrip("/")).is_file(), logo


def test_links_from_ai_clients_reuse_an_existing_sign_in() -> None:
    """view_url/download_url open in a new tab: the token must be shared across tabs
    and a missing one first requested silently, or every link asks to sign in again."""
    from ci_admin.api import STATIC

    app = (STATIC / "app.js").read_text()
    assert 'keep.set("token", body.access_token)' in app and "localStorage.getItem" in app
    assert 'q.set("prompt", silent ? "none" : "select_account")' in app
    # In-app browsers (ChatGPT's) can drop sessionStorage on the round trip: a silent
    # failure is recognised by its error code, the sign-in in flight is also kept in
    # localStorage, the page to return to travels in the state, and a lost sign-in
    # shows the button instead of trying again (no redirect loop).
    assert 'SILENT_ERRORS.includes(params.get("error"))' in app
    assert 'keep.set("flow:" + state, v)' in app and "returnPathOf(state)" in app
    assert "canSignInSilently() && !signInNote" in app
    assert 'keep.set("signed_out", "1")' in app


def test_the_overview_says_when_its_stored_counts_were_taken() -> None:
    """With stored counts (migration 0038) some Overview numbers are as of the last
    run: the page says which and when, only then, and Requeue Failed says the failed
    count will not move yet."""
    from ci_admin.api import STATIC

    app = (STATIC / "app.js").read_text()
    page = app[app.index("async function overview()") : app.index("async function schedulePage()")]
    assert 'd.counts_as_of ? h("p", { class: "muted small", style: "margin:-14px 0 16px" },' in page
    assert (
        "`Published messages, the failed count and the charts below are as of"
        " ${short(d.counts_as_of)}. They update after each capture or processing run;"
        " everything else on this page is live.`" in page
    )
    assert '`${r.requeued} failed ${r.requeued === 1 ? "message" : "messages"} requeued.`' in page
    assert (
        '(d.counts_as_of ? " The failed count here updates after the next processing run." : "")'
        in page
    )


def test_the_console_keeps_no_search_history() -> None:
    """Searches are not remembered in the browser (Matthew, 2026-11-18); a list an
    earlier version saved is deleted when the page loads."""
    from ci_admin.api import STATIC

    app = (STATIC / "app.js").read_text()
    assert 'keep.del("recent_searches")' in app
    assert 'set("recent_searches"' not in app and "Recent Searches" not in app
