-- Overview compares all four sources by event time, using the existing
-- (dataset_key, occurred_at) index. An edit doesn't increment the count.
-- Publication here is an operational state, not a reader permission.
SET search_path = ci, public;

CREATE VIEW ops_source_activity AS
SELECT sc.provider, c.kind,
       floor(extract(epoch FROM (now() - c.occurred_at)) / 3600)::int AS hours_ago,
       count(*) AS records, count(c.active_version_id) AS published
FROM communications c JOIN source_connections sc ON sc.id = c.connection_id
WHERE c.dataset_key = ci.active_dataset() AND c.lifecycle_state = 'active'
  AND c.occurred_at > now() - interval '24 hours' AND c.occurred_at <= now()
  AND sc.provider IN ('email','teams','dialpad','fireflies')
GROUP BY 1, 2, 3;

GRANT SELECT ON ops_source_activity TO ci_operator;
