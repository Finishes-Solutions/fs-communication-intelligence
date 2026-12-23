-- An older Fireflies import that one named person may read.
-- Records of the source from before private_before are readable only by the account
-- private_to (Entra object id), whatever other source rules or MCP limits allow.
-- It only narrows: that person still needs a Fireflies source rule.
SET search_path = ci, public;

ALTER TABLE conversation_sources
    ADD COLUMN private_before timestamptz,
    ADD COLUMN private_to text,
    ADD CONSTRAINT conversation_private_archive CHECK (
        (private_before IS NULL) = (private_to IS NULL)
        AND (private_before IS NULL
             OR (history_since IS NOT NULL AND history_since < private_before)));
GRANT UPDATE (private_before, private_to) ON conversation_sources TO ci_operator;

-- Same rows and columns as migration 0054, with the two columns added at the end.
CREATE OR REPLACE VIEW published_conversations AS
SELECT pc.*, sc.provider, cv.scope_id, cv.roster_complete, cv.signal_no,
       CASE WHEN pc.occurred_at>=a.activated_at AND cv.actionable AND (sc.provider <> 'fireflies' OR cv.facts->>'schema'='2') THEN cv.facts END AS facts, a.activated_at,
       ((sc.provider <> 'fireflies' OR coalesce(cv.facts->>'schema'='2',false)) AND cv.actionable AND pc.occurred_at>=a.activated_at)
           AS actionable, cv.meeting_key, cv.details, a.private_before, a.private_to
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
