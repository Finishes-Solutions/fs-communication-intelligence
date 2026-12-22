-- Different Fireflies owners can have their own copy of one recording.
-- Group authorized hits at read time. Never combine their participants or ACLs.
SET search_path = ci, public;

ALTER TABLE conversation_versions ADD COLUMN meeting_key text;

-- Even pre-upgrade Fireflies records must never enter the Relay feed.
CREATE OR REPLACE VIEW published_conversations AS
SELECT pc.*, sc.provider, cv.scope_id, cv.roster_complete, cv.signal_no,
       CASE WHEN sc.provider <> 'fireflies' THEN cv.facts END AS facts,a.activated_at,
       (sc.provider <> 'fireflies' AND cv.actionable AND pc.occurred_at>=a.activated_at)
           AS actionable,cv.meeting_key
FROM published_communications pc JOIN conversation_versions cv
 ON pc.active_version_id=cv.version_id
JOIN source_connections sc ON sc.id=pc.connection_id AND sc.enabled
JOIN conversation_sources a ON a.connection_id=sc.id AND a.enabled AND a.dataset=pc.dataset_key
JOIN runtime_config r ON r.is_active AND sc.provider=ANY(r.enabled_providers);
