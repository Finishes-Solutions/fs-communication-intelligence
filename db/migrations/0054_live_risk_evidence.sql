-- A meeting needs the new evidence contract. Replaying older rows cannot enable them.
SET search_path = ci, public;
CREATE OR REPLACE VIEW published_conversations AS
SELECT pc.*, sc.provider, cv.scope_id, cv.roster_complete, cv.signal_no,
       CASE WHEN pc.occurred_at>=a.activated_at AND cv.actionable AND (sc.provider <> 'fireflies' OR cv.facts->>'schema'='2') THEN cv.facts END AS facts, a.activated_at,
       ((sc.provider <> 'fireflies' OR coalesce(cv.facts->>'schema'='2',false)) AND cv.actionable AND pc.occurred_at>=a.activated_at)
           AS actionable, cv.meeting_key, cv.details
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
