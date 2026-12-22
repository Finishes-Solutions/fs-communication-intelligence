-- Start with conversation versions so Teams reads don't scan the entire email
-- archive. The same publication, exclusion, source and active-version gates
-- apply. OFFSET 0 keeps the two keyed lookups correlated to each version.
SET search_path = ci, public;

CREATE OR REPLACE VIEW published_conversations AS
SELECT pc.*, sc.provider, cv.scope_id, cv.roster_complete, cv.signal_no,
       CASE WHEN sc.provider <> 'fireflies' THEN cv.facts END AS facts, a.activated_at,
       (sc.provider <> 'fireflies' AND cv.actionable AND pc.occurred_at>=a.activated_at)
           AS actionable, cv.meeting_key
FROM conversation_versions cv
CROSS JOIN LATERAL (
    SELECT communication_id FROM communication_versions WHERE id=cv.version_id OFFSET 0
) v
CROSS JOIN LATERAL (
    SELECT p.* FROM published_communications p
    WHERE p.id=v.communication_id AND p.active_version_id=cv.version_id OFFSET 0
) pc
JOIN source_connections sc ON sc.id=pc.connection_id AND sc.enabled
JOIN conversation_sources a ON a.connection_id=sc.id AND a.enabled AND a.dataset=pc.dataset_key
JOIN runtime_config r ON r.is_active AND sc.provider=ANY(r.enabled_providers);
