-- Progress for operators, including an initial import which has no watermark yet.
-- No bodies, account identifiers, rosters or provider URLs leave the view.
SET search_path = ci, public;

CREATE VIEW ops_conversation_coverage AS
WITH partitions AS (
    SELECT connection_id, stream, max(checked_at) AS last_check,
           count(*) FILTER (WHERE failure_code IS NOT NULL) AS gaps,
           count(*) FILTER (WHERE failure_code IS NULL AND through_at IS NOT NULL
                              AND partition_key LIKE 'teams/%') AS teams_checked,
           count(*) FILTER (WHERE failure_code IS NULL AND through_at IS NOT NULL
                              AND partition_key LIKE 'users/%') AS accounts_checked
    FROM conversation_partitions GROUP BY connection_id, stream
), progress AS (
    SELECT connection_id, stream, w.through_at, w.counts, p.last_check,
           p.gaps, p.teams_checked, p.accounts_checked
    FROM partitions p FULL JOIN conversation_watermarks w USING (connection_id, stream)
), indexed AS (
    SELECT connection_id, count(*) FILTER (WHERE occurred_at<activated_at) AS history_count,
           count(*) FILTER (WHERE occurred_at>=activated_at) AS live_count
    FROM published_conversations GROUP BY connection_id
)
SELECT sc.provider, a.activated_at, a.enabled, a.dataset, p.stream, p.through_at, p.counts,
       coalesce(p.gaps,0) AS gaps, coalesce(p.teams_checked,0) AS teams_checked,
       coalesce(p.accounts_checked,0) AS accounts_checked, p.last_check,
       CASE p.stream WHEN 'history' THEN coalesce(i.history_count,0)
                     WHEN 'live' THEN coalesce(i.live_count,0) END AS searchable
FROM conversation_sources a JOIN source_connections sc ON a.connection_id=sc.id
LEFT JOIN progress p USING (connection_id)
LEFT JOIN indexed i USING (connection_id);

GRANT SELECT ON ops_conversation_coverage TO ci_operator;
