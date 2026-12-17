-- 0044_activity_log.sql
-- The audit log becomes readable in the console, and says what was asked
-- (Matthew, 2026-12-17: "see all the searches via MCP people are making").
--
-- Until now each retrieval call recorded who (Entra object id), when, the action
-- and the ids returned; never the words searched for (decision FF-D9), and
-- nobody but the database administrator could read the table.
--
--   source         where the call came from: 'mcp' (Claude, ChatGPT, Copilot, AMP),
--                  'console' (the admin console and its read-only email page) or
--                  'link' (a download link opened without sign-in). NULL = before
--                  this migration, or the CLI.
--   actor_address  the caller's sign-in address, so the page can show a name.
--                  Earlier rows are named from the same person's later rows.
--   request        what was asked: the tool or console call and its arguments,
--                  including search words. Search words can be sensitive in
--                  themselves, so this column is emptied after
--                  AUDIT_REQUEST_DAYS (default 90) by purge_audit_requests(),
--                  which the ingestion app calls on its timer. The rest of the
--                  row (who, when, action, ids) is kept.
--
-- ci_operator (the console's admin pages) may now read the table; ci_search and
-- ci_ingest still only insert. Columns are added without a default, so nothing is
-- rewritten; the indexes build in seconds at the table's size (about 130,000 rows
-- on the dev server), during which inserts wait: lock_timeout makes the migration
-- fail cleanly instead of queueing behind a long transaction.

SET search_path = ci, public;
SET lock_timeout = '30s';

ALTER TABLE audit_events
    ADD COLUMN source text CHECK (source IN ('mcp', 'console', 'link')),
    ADD COLUMN actor_address text,
    ADD COLUMN request jsonb;

-- One person's activity, newest first.
CREATE INDEX audit_events_actor ON audit_events (actor_id, occurred_at DESC);
-- The newest row that names a person (their address).
CREATE INDEX audit_events_actor_named ON audit_events (actor_id, occurred_at DESC)
    WHERE actor_address IS NOT NULL;
-- The rows whose request is still kept, oldest first (the purge).
CREATE INDEX audit_events_request_kept ON audit_events (occurred_at)
    WHERE request IS NOT NULL;

-- Empties `request` on rows older than keep_days (0 = all of them). Returns how
-- many rows were emptied. SECURITY DEFINER: ci_ingest cannot read or update the
-- table itself.
CREATE FUNCTION purge_audit_requests(keep_days integer) RETURNS bigint
LANGUAGE sql SECURITY DEFINER
SET search_path = ci, public, pg_temp
AS $$
    WITH emptied AS (
        UPDATE audit_events SET request = NULL
        WHERE request IS NOT NULL
          AND occurred_at < now() - make_interval(days => greatest(keep_days, 0))
        RETURNING 1)
    SELECT count(*) FROM emptied
$$;

REVOKE ALL ON FUNCTION purge_audit_requests(integer) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION purge_audit_requests(integer) TO ci_ingest, ci_operator;
GRANT SELECT ON audit_events TO ci_operator;
