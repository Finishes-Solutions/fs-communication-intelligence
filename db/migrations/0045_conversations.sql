-- Explicit company capture and recipient policies. Nothing enabled on upgrade.
SET search_path = ci, public;

CREATE TABLE conversation_sources (
    connection_id uuid REFERENCES source_connections PRIMARY KEY,
    dataset text NOT NULL REFERENCES datasets(dataset_key),
    activated_at timestamptz NOT NULL,
    approved_by text NOT NULL,
    enabled boolean NOT NULL DEFAULT false,
    corpus_id uuid NOT NULL REFERENCES corpora
);
CREATE TABLE conversation_watermarks (
    connection_id uuid REFERENCES conversation_sources,
    stream text NOT NULL,
    through_at timestamptz NOT NULL,
    counts jsonb NOT NULL,
    PRIMARY KEY (connection_id,stream)
);
GRANT SELECT,INSERT,UPDATE(enabled) ON conversation_sources TO ci_operator;
GRANT SELECT ON conversation_sources TO ci_ingest;
GRANT SELECT,INSERT,UPDATE ON conversation_watermarks TO ci_ingest;
GRANT SELECT ON conversation_watermarks TO ci_operator;

-- A company enrollment is an operator approval for future containers too.
-- Keep each native container separate for exclusions and grants. A paused
-- container is never re-enabled by rediscovery.
CREATE FUNCTION enroll_container(cid uuid, sk text, native text, label text)
RETURNS uuid LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,ci AS $$
DECLARE sid uuid;
BEGIN
    INSERT INTO source_scopes(connection_id,scope_kind,native_scope_id,display_label,
        corpus_id,scope_state,test_approved,production_approved,backfill_since,
        policy_version,approved_by,approved_at)
    SELECT cid,sk,native,label,a.corpus_id,'enrolled',a.dataset='test',a.dataset='production',
        a.activated_at-interval '720 hours','company-v1',a.approved_by,a.activated_at
    FROM conversation_sources a JOIN source_connections s ON a.connection_id=s.id
    JOIN runtime_config r ON r.is_active AND s.provider=ANY(r.enabled_providers)
    WHERE a.connection_id=cid AND a.enabled AND s.enabled AND a.dataset=ci.active_dataset()
      AND ((s.provider='teams' AND sk IN ('teams_chat','teams_channel'))
        OR (s.provider='dialpad' AND sk='dialpad_user')
        OR (s.provider='fireflies' AND sk='fireflies_user'))
    ON CONFLICT (connection_id,scope_kind,native_scope_id) DO NOTHING;
    SELECT id INTO sid FROM source_scopes WHERE connection_id=cid AND scope_kind=sk
      AND native_scope_id=native AND scope_state='enrolled'
      AND CASE ci.active_dataset() WHEN 'test' THEN test_approved
           WHEN 'production' THEN production_approved ELSE false END
      AND NOT EXISTS (SELECT FROM exclusions e WHERE e.revoked_at IS NULL
        AND e.exclusion_kind='scope' AND e.scope_kind=sk AND e.native_scope_id=native);
    RETURN sid;
END $$;
REVOKE ALL ON FUNCTION enroll_container FROM PUBLIC;
GRANT EXECUTE ON FUNCTION enroll_container TO ci_ingest;

CREATE TABLE conversation_versions (
    version_id uuid PRIMARY KEY REFERENCES communication_versions ON DELETE CASCADE,
    scope_id uuid NOT NULL REFERENCES source_scopes,
    roster_complete boolean NOT NULL,
    modified_at timestamptz NOT NULL,
    actionable boolean NOT NULL DEFAULT false,
    facts jsonb,
    signal_no bigint UNIQUE GENERATED ALWAYS AS IDENTITY
);
GRANT SELECT,INSERT,UPDATE ON conversation_versions TO ci_ingest;
CREATE VIEW published_conversations AS
SELECT pc.*, sc.provider, cv.scope_id, cv.roster_complete, cv.signal_no,cv.facts,a.activated_at,
       (cv.actionable AND pc.occurred_at>=a.activated_at) AS actionable
FROM published_communications pc JOIN conversation_versions cv
 ON pc.active_version_id=cv.version_id
JOIN source_connections sc ON sc.id=pc.connection_id AND sc.enabled
JOIN conversation_sources a ON a.connection_id=sc.id AND a.enabled AND a.dataset=pc.dataset_key
JOIN runtime_config r ON r.is_active AND sc.provider=ANY(r.enabled_providers);
GRANT SELECT ON published_conversations TO ci_search;

-- An individual policy replaces inherited access, including legacy Reader.All.
-- Keep managed IDs after removal so old tokens cannot reactivate legacy grants.
CREATE TABLE managed_readers (oid text PRIMARY KEY);
CREATE TABLE reader_policies (
    policy_key text PRIMARY KEY,
    name text NOT NULL,
    members text[] NOT NULL,
    grants jsonb NOT NULL CHECK(jsonb_typeof(grants)='array'),
    revision integer NOT NULL DEFAULT 1,
    updated_by text NOT NULL,
    updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX reader_members ON reader_policies USING gin(members);
GRANT SELECT,INSERT,UPDATE ON reader_policies TO ci_operator;
GRANT SELECT,INSERT ON managed_readers TO ci_operator;
CREATE FUNCTION reader_policy(reader_id text) RETURNS jsonb LANGUAGE sql STABLE
SECURITY DEFINER SET search_path=pg_catalog,ci AS $$
 SELECT CASE WHEN EXISTS(SELECT FROM managed_readers WHERE oid=reader_id)
 THEN coalesce((SELECT grants FROM reader_policies WHERE policy_key='person:'||reader_id),
      (SELECT jsonb_agg(g) FROM reader_policies p, jsonb_array_elements(p.grants) g
       WHERE members @> ARRAY[reader_id] AND policy_key LIKE 'group:%'),'[]'::jsonb) END
$$;
REVOKE ALL ON FUNCTION reader_policy FROM PUBLIC;
GRANT EXECUTE ON FUNCTION reader_policy TO ci_search,ci_operator;

CREATE FUNCTION reads_item(item uuid, rules jsonb, me text, source text, risks boolean)
RETURNS boolean LANGUAGE sql STABLE SECURITY DEFINER SET search_path=pg_catalog,ci AS $$
WITH selected AS (
 SELECT g->>'mode' AS mode,g->'values' AS targets
 FROM jsonb_array_elements(rules) g
 WHERE g->>'source'=source AND (risks OR g->>'mode'<>'risks')
), roster AS (
 SELECT array_agg(DISTINCT p.email_normalized) AS people,
   bool_and(p.email_normalized IS NOT NULL) AND count(*)>0 AS known
 FROM communication_participants cp JOIN participants p ON p.id=cp.participant_id
 WHERE cp.communication_id=item AND cp.role NOT IN ('mentioned','speaker')
), evidence AS (
 SELECT pc.id, em.mailbox_address, cv.scope_id, cv.roster_complete
 FROM published_communications pc
 LEFT JOIN published_email_messages em ON em.communication_id=pc.id
 LEFT JOIN conversation_versions cv ON pc.active_version_id=cv.version_id
 JOIN source_connections sc ON sc.id=pc.connection_id
 WHERE pc.id=item AND sc.provider=source
)
SELECT EXISTS(SELECT FROM selected s,roster r,evidence e WHERE
   s.mode IN ('all','risks')
   OR (s.mode='own' AND CASE WHEN source='email' THEN e.mailbox_address=me
       ELSE me=ANY(r.people) END)
   OR (s.mode='account' AND CASE WHEN source='email' THEN s.targets ? e.mailbox_address
       ELSE s.targets ? e.scope_id::text END)
   OR (s.mode='any' AND s.targets ?| r.people)
   OR (s.mode='among' AND r.known AND (source='email' OR e.roster_complete)
       AND s.targets ?& r.people))
$$;
REVOKE ALL ON FUNCTION reads_item FROM PUBLIC;
GRANT EXECUTE ON FUNCTION reads_item TO ci_search;

-- Independent Graph checkpoints. No payloads or bearer URLs in progress records.
CREATE TABLE conversation_partitions (
    connection_id uuid REFERENCES conversation_sources,
    stream text NOT NULL,
    partition_key text NOT NULL,
    through_at timestamptz,
    failure_code text,
    checked_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY(connection_id,stream,partition_key)
);
GRANT SELECT,INSERT,UPDATE ON conversation_partitions TO ci_ingest;
GRANT SELECT ON conversation_partitions TO ci_operator;
