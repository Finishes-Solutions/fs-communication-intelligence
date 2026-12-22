-- One polling schedule per enrolled connection. The email scheduler is separate.
SET search_path = ci, public;

CREATE TABLE conversation_schedules (
    connection_id uuid PRIMARY KEY REFERENCES conversation_sources(connection_id),
    scheduled boolean NOT NULL DEFAULT true,
    interval_min integer NOT NULL DEFAULT 5 CHECK (interval_min IN (5,10,15,30,60,120,240,720,1440)),
    start_hour integer NOT NULL DEFAULT 0 CHECK (start_hour BETWEEN 0 AND 23),
    end_hour integer NOT NULL DEFAULT 24 CHECK (end_hour BETWEEN 1 AND 24 AND end_hour > start_hour),
    time_zone text NOT NULL DEFAULT 'America/Chicago',
    weekdays_only boolean NOT NULL DEFAULT false,
    requested_at timestamptz,
    started_at timestamptz,
    finished_at timestamptz,
    last_status text CHECK (last_status IN ('running','completed','failed')),
    revision integer NOT NULL DEFAULT 0
);
INSERT INTO conversation_schedules(connection_id) SELECT connection_id FROM conversation_sources;
GRANT SELECT, INSERT ON conversation_schedules TO ci_operator, ci_ingest;
GRANT UPDATE(scheduled, interval_min, start_hour, end_hour, time_zone, weekdays_only,
    requested_at, revision) ON conversation_schedules TO ci_operator;
GRANT UPDATE(requested_at, started_at, finished_at, last_status) ON conversation_schedules TO ci_ingest;

-- Only readers of the published call may see the recap. A signed provider event can
-- arrive before a transcript, so it is held separately until the call is published.
CREATE TABLE dialpad_recaps (
    connection_id uuid REFERENCES conversation_sources(connection_id),
    native_id text NOT NULL,
    occurred_at timestamptz NOT NULL,
    summary text NOT NULL CHECK (length(summary) BETWEEN 1 AND 30000),
    PRIMARY KEY (connection_id, native_id)
);
GRANT SELECT, INSERT, UPDATE ON dialpad_recaps TO ci_ingest;
CREATE VIEW published_dialpad_recaps AS
SELECT c.id AS communication_id, r.summary
FROM published_conversations c JOIN dialpad_recaps r USING(connection_id, native_id)
WHERE c.provider='dialpad' AND c.kind='call' AND c.occurred_at=r.occurred_at;
GRANT SELECT ON published_dialpad_recaps TO ci_search;

-- A Dialpad line can talk to many parties. Match the full unordered set of
-- endpoints, within the same source scope, never just a name or a shared line.
CREATE FUNCTION conversation_key(provider text, kind text, details jsonb, message_id uuid)
RETURNS text LANGUAGE sql IMMUTABLE AS $$
    SELECT CASE
    WHEN provider='teams' AND kind='channel_message' THEN
        coalesce(substring(details->>'link' FROM '[?&]parentMessageId=([^&]+)'), message_id::text)
    WHEN provider='teams' THEN 'chat'
    WHEN provider='dialpad' THEN (
        SELECT CASE WHEN count(*)>=2 AND count(DISTINCT n)>=2
           AND bool_and(coalesce(length(n)>=5,false)) THEN string_agg(n,',' ORDER BY n)
           ELSE message_id::text END
        FROM (
            SELECT regexp_replace(t->>'address','[^0-9]','','g') n
            FROM jsonb_array_elements(coalesce(details->'recipients','[]') ||
                jsonb_build_array(details->'sender')) t
        ) numbers)
    ELSE message_id::text END
$$;
