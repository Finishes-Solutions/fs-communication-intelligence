-- 0059_console_pages.sql
-- Which optional console pages one person may open (Matthew, 2026-12-22: a viewer
-- should not see pages they do not need, not just be unable to change them).
--
-- No row: every read-only page, as before. A row: only the pages listed, plus
-- communications and search, which every console reader has. Console admins are
-- never narrowed. The console's server checks this on every call
-- (ci_admin.pages); it changes no reading right: which records a person may read
-- still comes from their role, source rules and reader limits.
--
-- Keyed by Entra object id, like reader_policies.

SET search_path = ci, public;

CREATE TABLE console_pages (
    oid        text PRIMARY KEY CHECK (oid = lower(oid) AND oid <> ''),
    pages      text[] NOT NULL CHECK (pages <@ ARRAY[
                   'files', 'actionable', 'risks', 'knowledge', 'reports',
                   'overview', 'pipeline', 'messages', 'connections']::text[]),
    updated_by text NOT NULL,
    updated_at timestamptz NOT NULL DEFAULT now()
);

REVOKE ALL ON console_pages FROM PUBLIC;
GRANT SELECT, INSERT, UPDATE, DELETE ON console_pages TO ci_operator;
