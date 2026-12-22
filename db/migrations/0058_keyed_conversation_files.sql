-- Call summaries and conversation files, looked up from the summary or the file.
-- Both views joined published_conversations, which PostgreSQL expects to return one
-- row, so it compared every recap (and every file) with every conversation record.
-- Measured on the dev server 2026-12-22: one call's summaries 28 s, all files 5 s.
-- Here each summary or file finds its own record by key, then the same publication
-- rules apply (published_conversations, migration 0054): published and active
-- version, enabled connection and source, matching dataset, enabled provider.
-- Same columns and rows; no grants change.
SET search_path = ci, public;

CREATE OR REPLACE VIEW published_call_summaries AS
SELECT pc.id AS communication_id, s.summary, s.embedding, s.kind
FROM (
    SELECT v.communication_id AS id, cs.version_id, NULL::timestamptz AS occurred_at,
           cs.summary, cs.embedding, 'ai_summary'::text AS kind
    FROM call_summaries cs CROSS JOIN LATERAL (
        SELECT communication_id FROM communication_versions WHERE id = cs.version_id OFFSET 0
    ) v
    UNION ALL
    SELECT c.id, NULL, r.occurred_at, r.summary, r.embedding, 'dialpad_recap'::text
    FROM dialpad_recaps r CROSS JOIN LATERAL (
        SELECT id FROM communications
        WHERE dataset_key = ci.active_dataset() AND connection_id = r.connection_id
          AND native_id = r.native_id OFFSET 0
    ) c
) s
CROSS JOIN LATERAL (
    SELECT p.* FROM published_communications p WHERE p.id = s.id OFFSET 0
) pc
JOIN source_connections sc ON sc.id = pc.connection_id AND sc.enabled AND sc.provider = 'dialpad'
JOIN conversation_sources a ON a.connection_id = sc.id AND a.enabled AND a.dataset = pc.dataset_key
JOIN runtime_config rc ON rc.is_active AND sc.provider = ANY (rc.enabled_providers)
WHERE pc.kind = 'call'
  AND (s.version_id IS NULL OR s.version_id = pc.active_version_id)
  AND (s.occurred_at IS NULL OR s.occurred_at = pc.occurred_at)
  AND EXISTS (SELECT FROM conversation_versions cv WHERE cv.version_id = pc.active_version_id);

CREATE OR REPLACE VIEW published_conversation_files AS
SELECT pc.id AS communication_id, f.version_id AS active_version_id, sc.provider, f.name, f.kind,
       f.sha256 AS file_id, f.content_type, f.size_bytes, f.failure
FROM conversation_files f
CROSS JOIN LATERAL (
    SELECT communication_id FROM communication_versions WHERE id = f.version_id OFFSET 0
) v
CROSS JOIN LATERAL (
    SELECT p.* FROM published_communications p
    WHERE p.id = v.communication_id AND p.active_version_id = f.version_id OFFSET 0
) pc
JOIN source_connections sc ON sc.id = pc.connection_id AND sc.enabled
JOIN conversation_sources a ON a.connection_id = sc.id AND a.enabled AND a.dataset = pc.dataset_key
JOIN runtime_config rc ON rc.is_active AND sc.provider = ANY (rc.enabled_providers);
