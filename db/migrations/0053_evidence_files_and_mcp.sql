SET search_path = ci, public;

-- Keep evidence pointers version-local. No provider URLs, bearer tokens or drive paths.
CREATE TABLE conversation_files (
    version_id uuid REFERENCES conversation_versions ON DELETE CASCADE,
    name text NOT NULL CHECK(length(name) BETWEEN 1 AND 255),
    kind text NOT NULL CHECK(kind IN ('upload','mms','transcript')),
    sha256 text CHECK(sha256 ~ '^[a-f0-9]{64}$'),
    size_bytes bigint CHECK(size_bytes >= 0),
    content_type text,
    failure text,
    checked_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (version_id,kind,name),
    CHECK ((sha256 IS NULL) = (failure IS NOT NULL))
);
GRANT SELECT,INSERT,UPDATE ON conversation_files TO ci_ingest;
GRANT SELECT ON published_conversations TO ci_ingest;
CREATE VIEW published_conversation_files AS
SELECT c.id AS communication_id, c.active_version_id, c.provider, f.name, f.kind,
       f.sha256 AS file_id, f.content_type, f.size_bytes, f.failure
FROM published_conversations c JOIN conversation_files f ON f.version_id=c.active_version_id;
GRANT SELECT ON published_conversation_files TO ci_search;

-- An MCP rule can only narrow the normal reader check. Tool and data grants are
-- matched in the SAME policy so a group's download permission cannot be combined
-- with a different group's search-only data.
CREATE TABLE managed_mcp_readers (oid text PRIMARY KEY);
CREATE TABLE mcp_policies (LIKE reader_policies INCLUDING ALL, tools text[] NOT NULL);
GRANT SELECT,INSERT ON managed_mcp_readers TO ci_operator;
GRANT SELECT,INSERT,UPDATE ON mcp_policies TO ci_operator;
CREATE FUNCTION mcp_policy(reader_id text, tool text) RETURNS jsonb LANGUAGE sql STABLE
SECURITY DEFINER SET search_path=pg_catalog,ci AS $$
 WITH selected AS (
   SELECT * FROM mcp_policies WHERE policy_key='person:'||reader_id
 ), applicable AS (
   SELECT * FROM selected
   UNION ALL
   SELECT * FROM mcp_policies WHERE members @> ARRAY[reader_id] AND policy_key LIKE 'group:%'
     AND NOT EXISTS (SELECT FROM selected)
 )
 SELECT CASE WHEN EXISTS (SELECT FROM managed_mcp_readers WHERE oid=reader_id)
   THEN coalesce((SELECT jsonb_agg(g) FROM applicable a, jsonb_array_elements(a.grants) g
      WHERE tool=ANY(a.tools)), '[]'::jsonb) END
$$;
REVOKE ALL ON FUNCTION mcp_policy FROM PUBLIC;
GRANT EXECUTE ON FUNCTION mcp_policy TO ci_search,ci_operator;

-- Anchor exact threads to a published message, including its source and container.
-- Calls and individual meetings never expand to other records on that phone or account.
CREATE FUNCTION mcp_reads_item(item uuid, rules jsonb, me text, src text, risks boolean)
RETURNS boolean LANGUAGE sql STABLE SECURITY DEFINER SET search_path=pg_catalog,ci AS $$
 SELECT CASE WHEN rules IS NULL THEN true
 WHEN rules @> jsonb_build_array(jsonb_build_object('source',src,'mode','all')) THEN true
 WHEN ci.reads_item(item,rules,me,src,risks) THEN true
 ELSE EXISTS (
   SELECT FROM jsonb_array_elements(rules) g, jsonb_array_elements_text(g->'values') anchor
   WHERE g->>'source'=src AND g->>'mode'='thread' AND (
     anchor=item::text OR CASE WHEN src='email' THEN EXISTS (
       SELECT FROM published_email_messages a JOIN published_email_messages b
         ON b.mailbox_address=a.mailbox_address AND b.conversation_id=a.conversation_id
       WHERE a.communication_id::text=anchor AND b.communication_id=item
         AND nullif(a.conversation_id,'') IS NOT NULL
     ) ELSE EXISTS (
       SELECT FROM published_conversations a JOIN published_conversations b
       ON a.connection_id=b.connection_id AND a.scope_id=b.scope_id AND a.kind=b.kind
       WHERE a.id::text=anchor AND b.id=item AND a.provider=src
         AND a.kind IN ('chat_message','channel_message')
         AND ci.conversation_key(a.provider,a.kind,a.details,a.id)
           =ci.conversation_key(b.provider,b.kind,b.details,b.id)
     ) END
   )
 ) END
$$;
REVOKE ALL ON FUNCTION mcp_reads_item FROM PUBLIC;
GRANT EXECUTE ON FUNCTION mcp_reads_item TO ci_search;
