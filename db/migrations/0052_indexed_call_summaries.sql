SET search_path = ci, public;

ALTER TABLE dialpad_recaps ADD COLUMN embedding vector(1536), ADD COLUMN embedding_model text;
CREATE TABLE call_summaries (
    version_id uuid PRIMARY KEY REFERENCES conversation_versions(version_id) ON DELETE CASCADE,
    summary text NOT NULL CHECK(length(summary) BETWEEN 1 AND 30000),
    embedding vector(1536) NOT NULL,
    embedding_model text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);
GRANT INSERT ON call_summaries TO ci_operator;
CREATE VIEW published_call_summaries AS
SELECT c.id AS communication_id, s.summary, s.embedding, 'ai_summary'::text AS kind
FROM published_conversations c JOIN call_summaries s ON s.version_id=c.active_version_id
WHERE c.provider='dialpad' AND c.kind='call'
UNION ALL
SELECT c.id, r.summary, r.embedding, 'dialpad_recap'::text
FROM published_conversations c JOIN dialpad_recaps r USING(connection_id,native_id)
WHERE c.provider='dialpad' AND c.kind='call' AND c.occurred_at=r.occurred_at;
GRANT SELECT ON published_call_summaries TO ci_search;
