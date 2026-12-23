-- 0060_faster_lookups.sql
-- The AI tool calls that still took 5 to 45 s, measured on the dev server on
-- 2026-12-23 (E8ds_v5, 1.37 million items, 4% CPU: how they were read, not the
-- server's size). Functions only, so it applies in seconds.
--
-- 1. published_window with a property or entity: canonical_names() was asked for every
--    email of the period (13 of 19 s for 132,000 emails). Now each different name is
--    looked at once. Same emails.
-- 2. published_tally: the columns a count needs, for reports.report_groups. Counting two
--    years built every email's summary, attachments, ratings and labels first.
-- 3. published_kg_mentions_of: entries named in more than 20,000 emails were joined with
--    every published email; looking them up is several times faster up to 200,000.
-- 4. published_files_named: a search by name finds the matching attachments first,
--    instead of building every file of the period. The caller compares the names again.
--
-- Who may read what is unchanged: these return published emails only and callers
-- still apply their grants (ci_retrieval.search._AUTH) to every row.

SET search_path = ci, public;

CREATE OR REPLACE FUNCTION published_window(
    since timestamptz DEFAULT NULL, until timestamptz DEFAULT NULL,
    ids uuid[] DEFAULT NULL, conversation text DEFAULT NULL,
    in_mailbox text DEFAULT NULL, from_address text DEFAULT NULL,
    property_like text DEFAULT NULL, entity_like text DEFAULT NULL)
RETURNS TABLE (communication_id uuid, corpus_id uuid, occurred_at timestamptz, title text,
               source_url text, mailbox_address text, direction text,
               internet_message_id text, content_fingerprint text, sender text,
               disposition text, summary text, action_text text, action_for text[],
               due_text text, risk_text text, properties text[], entities text[],
               yes_labels text[], uncertain_labels text[], attachments bigint,
               risk_impact text, risk_likelihood text, risk_reason text,
               conversation_id text)
LANGUAGE plpgsql STABLE SECURITY DEFINER
SET search_path = ci, public, pg_temp
-- Planned for the values given: a generic plan could not use the date index, the
-- id list, the conversation index or the sender's index.
SET plan_cache_mode = force_custom_plan
-- Sorts a period's emails in memory instead of on disk.
SET work_mem = '64MB'
AS $$
#variable_conflict use_column
BEGIN
    IF conversation IS NOT NULL THEN
        -- The conversation's emails by id (within `ids` when both are given).
        ids := ARRAY(SELECT em.communication_id FROM email_messages em
                     WHERE em.conversation_id = conversation
                       AND (ids IS NULL OR em.communication_id = ANY(ids)));
    ELSIF ids IS NULL AND until - since <= interval '31 days' THEN
        -- Both ends of a short period: its emails' ids first (0042, see above).
        ids := ARRAY(SELECT i.communication_id FROM published_ids(since, until) i);
        -- The ids hold the period now; with the dates still in the query the planner
        -- would make the same wrong estimate.
        since := NULL;
        until := NULL;
    END IF;
    -- Every column is what the published_* views show for the same email, as in
    -- published_labelled; an email without a classification has NULLs and empty
    -- lists there, as a LEFT JOIN to published_classifications would give.
    -- The optional filters are the caller's own (ci_retrieval.search._FILTERS:
    -- mailbox address, a 'from' address, text within a property or entity name,
    -- already escaped for LIKE); they are applied here, before the label lists,
    -- attachment counts and senders are built, so a narrow filter over a long
    -- period stays cheap. They only narrow.
    RETURN QUERY
    WITH dated AS MATERIALIZED (
        SELECT pc.id, pc.corpus_id, pc.occurred_at, pc.title, pc.source_url,
               pc.active_version_id, mb.primary_smtp_address, em.direction,
               em.internet_message_id, em.content_fingerprint, em.conversation_id
        FROM published_communications pc
        JOIN email_messages em ON em.communication_id = pc.id
        JOIN email_mailboxes mb ON mb.scope_id = em.mailbox_scope_id
        WHERE (since IS NULL OR pc.occurred_at >= since)
          AND (until IS NULL OR pc.occurred_at < until)
          AND (ids IS NULL OR pc.id = ANY(ids))
          AND (in_mailbox IS NULL OR mb.primary_smtp_address = in_mailbox)
          AND (from_address IS NULL OR pc.id IN (
                SELECT cp.communication_id
                FROM participants p
                JOIN communication_participants cp ON cp.participant_id = p.id
                WHERE p.email_normalized = from_address AND cp.role = 'from'))),
    runs AS MATERIALIZED (  -- the latest run of each version
        SELECT DISTINCT ON (r.version_id) r.id, r.version_id, r.disposition, r.summary,
               r.action_text, r.action_for, r.due_text, r.risk_text, r.properties, r.entities
        FROM classification_runs r
        WHERE r.version_id IN (SELECT dated.active_version_id FROM dated)
        ORDER BY r.version_id, r.id DESC),
    -- The names of the period as written, each once, that contain the text themselves
    -- or whose merged name does (what canonical_names gives, without asking it for
    -- every email).
    property_names AS MATERIALIZED (
        SELECT array_agg(n.name) AS found
        FROM (SELECT DISTINCT x.name FROM runs, unnest(runs.properties) AS x(name)
              WHERE property_like IS NOT NULL) n
        WHERE n.name ILIKE '%' || property_like || '%'
           OR kg_name_key('property', n.name) IN (
                SELECT m.key FROM kg_name_map m
                WHERE m.kind = 'property' AND m.label ILIKE '%' || property_like || '%')),
    entity_names AS MATERIALIZED (
        SELECT array_agg(n.name) AS found
        FROM (SELECT DISTINCT x.name FROM runs, unnest(runs.entities) AS x(name)
              WHERE entity_like IS NOT NULL) n
        WHERE n.name ILIKE '%' || entity_like || '%'
           OR kg_name_key('organization', n.name) IN (
                SELECT m.key FROM kg_name_map m
                WHERE m.kind = 'organization' AND m.label ILIKE '%' || entity_like || '%')),
    pub AS MATERIALIZED (
        SELECT d.*, r.id AS run_id, r.disposition, r.summary, r.action_text, r.action_for,
               r.due_text, r.risk_text, r.properties, r.entities
        FROM dated d
        LEFT JOIN runs r ON r.version_id = d.active_version_id
        WHERE (property_like IS NULL OR r.properties && (SELECT pn.found FROM property_names pn))
          AND (entity_like IS NULL OR r.entities && (SELECT en.found FROM entity_names en))),
    lab AS (
        SELECT l.run_id,
               array_agg(l.label ORDER BY l.label) FILTER (WHERE l.decision = 'yes') AS yes,
               array_agg(l.label ORDER BY l.label)
                   FILTER (WHERE l.decision IN ('review', 'unresolved')) AS uncertain
        FROM classification_labels l
        WHERE l.decision <> 'no' AND l.run_id IN (SELECT pub.run_id FROM pub)
        GROUP BY l.run_id),
    att AS (
        SELECT a.version_id, count(*) AS n
        FROM email_attachments a
        WHERE a.extraction_status <> 'skipped'
          AND a.version_id IN (SELECT pub.active_version_id FROM pub)
        GROUP BY a.version_id),
    snd AS (
        SELECT DISTINCT ON (cp.communication_id) cp.communication_id, p.email_normalized
        FROM communication_participants cp JOIN participants p ON p.id = cp.participant_id
        WHERE cp.role = 'from' AND cp.communication_id IN (SELECT pub.id FROM pub)
        ORDER BY cp.communication_id)
    SELECT pc.id, pc.corpus_id, pc.occurred_at, pc.title, pc.source_url,
           pc.primary_smtp_address, pc.direction, pc.internet_message_id,
           pc.content_fingerprint, snd.email_normalized,
           pc.disposition, pc.summary, pc.action_text, pc.action_for, pc.due_text,
           pc.risk_text, coalesce(pc.properties, '{}'), coalesce(pc.entities, '{}'),
           coalesce(lab.yes, '{}'), coalesce(lab.uncertain, '{}'), coalesce(att.n, 0),
           rr.impact, rr.likelihood, rr.reason, pc.conversation_id
    FROM pub pc
    LEFT JOIN lab ON lab.run_id = pc.run_id
    LEFT JOIN att ON att.version_id = pc.active_version_id
    LEFT JOIN snd ON snd.communication_id = pc.id
    LEFT JOIN risk_ratings rr ON rr.version_id = pc.active_version_id;
END
$$;

CREATE OR REPLACE FUNCTION published_tally(
    since timestamptz, until timestamptz, in_mailbox text, from_address text,
    property_like text, entity_like text, parts text[], labels text[])
RETURNS TABLE (communication_id uuid, corpus_id uuid, occurred_at timestamptz,
               mailbox_address text, internet_message_id text, content_fingerprint text,
               sender text, disposition text, properties text[], entities text[],
               yes_labels text[])
LANGUAGE plpgsql STABLE SECURITY DEFINER
SET search_path = ci, public, pg_temp
SET plan_cache_mode = force_custom_plan
SET work_mem = '64MB'
AS $$
#variable_conflict use_column
DECLARE
    with_sender boolean := 'sender' = ANY(parts);
    with_properties boolean := 'properties' = ANY(parts);
    with_entities boolean := 'entities' = ANY(parts);
BEGIN
    RETURN QUERY
    WITH dated AS MATERIALIZED (
        SELECT pc.id, pc.corpus_id, pc.occurred_at, pc.active_version_id,
               mb.primary_smtp_address, em.internet_message_id, em.content_fingerprint
        FROM published_communications pc
        JOIN email_messages em ON em.communication_id = pc.id
        JOIN email_mailboxes mb ON mb.scope_id = em.mailbox_scope_id
        WHERE (since IS NULL OR pc.occurred_at >= since)
          AND (until IS NULL OR pc.occurred_at < until)
          AND (in_mailbox IS NULL OR mb.primary_smtp_address = in_mailbox)
          AND (from_address IS NULL OR pc.id IN (
                SELECT cp.communication_id
                FROM participants p
                JOIN communication_participants cp ON cp.participant_id = p.id
                WHERE p.email_normalized = from_address AND cp.role = 'from'))),
    runs AS MATERIALIZED (  -- the latest run of each version
        SELECT DISTINCT ON (r.version_id) r.id, r.version_id, r.disposition,
               CASE WHEN with_properties OR property_like IS NOT NULL THEN r.properties END
                   AS properties,
               CASE WHEN with_entities OR entity_like IS NOT NULL THEN r.entities END AS entities
        FROM classification_runs r
        WHERE r.version_id IN (SELECT dated.active_version_id FROM dated)
        ORDER BY r.version_id, r.id DESC),
    -- The names of the period as written, each once, that contain the text themselves
    -- or whose merged name does (what canonical_names gives, without asking it for
    -- every email).
    property_names AS MATERIALIZED (
        SELECT array_agg(n.name) AS found
        FROM (SELECT DISTINCT x.name FROM runs, unnest(runs.properties) AS x(name)
              WHERE property_like IS NOT NULL) n
        WHERE n.name ILIKE '%' || property_like || '%'
           OR kg_name_key('property', n.name) IN (
                SELECT m.key FROM kg_name_map m
                WHERE m.kind = 'property' AND m.label ILIKE '%' || property_like || '%')),
    entity_names AS MATERIALIZED (
        SELECT array_agg(n.name) AS found
        FROM (SELECT DISTINCT x.name FROM runs, unnest(runs.entities) AS x(name)
              WHERE entity_like IS NOT NULL) n
        WHERE n.name ILIKE '%' || entity_like || '%'
           OR kg_name_key('organization', n.name) IN (
                SELECT m.key FROM kg_name_map m
                WHERE m.kind = 'organization' AND m.label ILIKE '%' || entity_like || '%')),
    pub AS MATERIALIZED (
        SELECT d.*, r.id AS run_id, r.disposition, r.properties, r.entities
        FROM dated d
        LEFT JOIN runs r ON r.version_id = d.active_version_id
        WHERE (property_like IS NULL OR r.properties && (SELECT pn.found FROM property_names pn))
          AND (entity_like IS NULL OR r.entities && (SELECT en.found FROM entity_names en))),
    -- A few labels: every run that has one, straight from the label index. Asked per
    -- email instead, the planner chose one index descent per label and email.
    few AS (
        SELECT l.run_id, array_agg(l.label ORDER BY l.label) AS yes
        FROM classification_labels l
        WHERE labels IS NOT NULL AND l.decision = 'yes' AND l.label = ANY(labels)
        GROUP BY l.run_id),
    snd AS (
        SELECT DISTINCT ON (cp.communication_id) cp.communication_id, p.email_normalized
        FROM communication_participants cp JOIN participants p ON p.id = cp.participant_id
        WHERE with_sender AND cp.role = 'from'
          AND cp.communication_id IN (SELECT pub.id FROM pub)
        ORDER BY cp.communication_id)
    SELECT pub.id, pub.corpus_id, pub.occurred_at, pub.primary_smtp_address,
           pub.internet_message_id, pub.content_fingerprint, snd.email_normalized,
           pub.disposition, coalesce(pub.properties, '{}'), coalesce(pub.entities, '{}'),
           coalesce(few.yes, every.yes, '{}')
    FROM pub
    LEFT JOIN few ON few.run_id = pub.run_id
    -- All labels: by the primary key (run first). IS TRUE keeps the partial index on
    -- (label, run) out, which would be scanned once per label.
    LEFT JOIN LATERAL (
        SELECT array_agg(l.label ORDER BY l.label) AS yes
        FROM classification_labels l
        WHERE labels IS NULL AND l.run_id = pub.run_id AND (l.decision = 'yes') IS TRUE
        OFFSET 0) every ON labels IS NULL
    LEFT JOIN snd ON snd.communication_id = pub.id;
END
$$;

REVOKE ALL ON FUNCTION published_tally(
    timestamptz, timestamptz, text, text, text, text, text[], text[]) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION published_tally(
    timestamptz, timestamptz, text, text, text, text, text[], text[]) TO ci_search;

CREATE OR REPLACE FUNCTION published_kg_mentions_of(
    roots bigint[] DEFAULT NULL, near bigint DEFAULT NULL,
    kinds text[] DEFAULT NULL, since timestamptz DEFAULT NULL)
RETURNS TABLE (communication_id uuid, corpus_id uuid, occurred_at timestamptz,
               entity_id bigint, kind text, key text, name_override text,
               detail_override text, written text, detail text, msg text)
LANGUAGE plpgsql STABLE SECURITY DEFINER
SET search_path = ci, public
AS $fn$
DECLARE
    ids uuid[];
BEGIN
    IF roots IS NULL AND near IS NULL THEN
        RETURN QUERY EXECUTE $q$
            SELECT pc.id, pc.corpus_id, pc.occurred_at, v.entity_id, r.kind, r.key,
                   r.name_override, r.detail_override, m.written, m.detail,
                   coalesce(em.internet_message_id, pc.id::text)
            FROM kg_mentions m
            JOIN kg_visible_entities v ON v.id = m.entity_id
            JOIN kg_entities r ON r.id = v.entity_id
            JOIN published_communications pc ON pc.active_version_id = m.version_id
            JOIN email_messages em ON em.communication_id = pc.id
            JOIN email_mailboxes mb ON mb.scope_id = em.mailbox_scope_id
            WHERE ($1::text[] IS NULL OR r.kind = ANY($1))
              AND ($2::timestamptz IS NULL OR pc.occurred_at >= $2)$q$ USING kinds, since;
        RETURN;
    END IF;
    -- The emails whose current version names the entries (or `near`).
    ids := ARRAY(
        SELECT DISTINCT c.id
        FROM kg_visible_entities v
        JOIN kg_mentions m ON m.entity_id = v.id
        JOIN communications c ON c.active_version_id = m.version_id
        WHERE v.entity_id = ANY(coalesce(roots, ARRAY[near])));
    -- Up to 200,000 are looked up one by one; more are hash-joined with all
    -- published emails, which is cheaper than that many lookups.
    RETURN QUERY EXECUTE format($q$
        WITH pub AS (
            SELECT pc.id, pc.corpus_id, pc.occurred_at, pc.active_version_id,
                   coalesce(em.internet_message_id, pc.id::text) AS msg
            FROM %s
            JOIN email_messages em ON em.communication_id = pc.id
            JOIN email_mailboxes mb ON mb.scope_id = em.mailbox_scope_id
            WHERE ($4::timestamptz IS NULL OR pc.occurred_at >= $4) %s)
        SELECT pub.id, pub.corpus_id, pub.occurred_at, v.entity_id, r.kind, r.key,
               r.name_override, r.detail_override, m.written, m.detail, pub.msg
        FROM pub
        JOIN kg_mentions m ON m.version_id = pub.active_version_id
        JOIN kg_visible_entities v ON v.id = m.entity_id
        JOIN kg_entities r ON r.id = v.entity_id
        WHERE ($2::bigint[] IS NULL OR v.entity_id = ANY($2))
          AND ($3::text[] IS NULL OR r.kind = ANY($3))$q$,
        CASE WHEN cardinality(ids) <= 200000 THEN 'published_communications pc'
             ELSE 'unnest($1) AS ids(id) JOIN published_communications pc ON pc.id = ids.id' END,
        CASE WHEN cardinality(ids) <= 200000 THEN 'AND pc.id = ANY($1)' ELSE '' END)
        USING ids, roots, kinds, since;
END
$fn$;

CREATE OR REPLACE FUNCTION published_files_named(
    since timestamptz, until timestamptz, words text)
RETURNS TABLE (communication_id uuid, corpus_id uuid, occurred_at timestamptz, title text,
               mailbox_address text, sender text, internet_message_id text,
               properties text[], entities text[], file_key text, attachment_id text,
               name text, content_type text, size_bytes bigint, extraction_status text,
               sha256 text, original_stored boolean)
LANGUAGE plpgsql STABLE SECURITY DEFINER
SET search_path = ci, public, pg_temp
-- Planned for the dates given: a generic plan could not use the date index.
SET plan_cache_mode = force_custom_plan
SET work_mem = '64MB'
AS $$
#variable_conflict use_column
DECLARE
    ids uuid[];
BEGIN
    -- The few emails that can match, before anything is checked or built for them.
    ids := ARRAY(
        SELECT DISTINCT c.id
        FROM email_attachments a
        JOIN communications c ON c.active_version_id = a.version_id
        WHERE (since IS NULL OR c.occurred_at >= since)
          AND (until IS NULL OR c.occurred_at < until)
          AND NOT a.is_inline AND a.extraction_status <> 'skipped'
          AND (a.name ILIKE '%' || words || '%' OR c.title ILIKE '%' || words || '%'
               OR c.id IN (SELECT cp.communication_id
                           FROM participants p
                           JOIN communication_participants cp ON cp.participant_id = p.id
                           WHERE cp.role = 'from'
                             AND p.email_normalized ILIKE '%' || words || '%')));
    RETURN QUERY
    WITH att AS MATERIALIZED (
        SELECT pc.id, pc.corpus_id, pc.occurred_at, pc.title, pc.active_version_id,
               a.native_attachment_id, a.name, a.content_type, a.size_bytes,
               a.extraction_status, a.sha256, a.original_stored_at IS NOT NULL AS stored
        FROM published_communications pc
        JOIN email_attachments a ON a.version_id = pc.active_version_id
        WHERE (since IS NULL OR pc.occurred_at >= since)
          AND (until IS NULL OR pc.occurred_at < until)
          AND NOT a.is_inline AND a.extraction_status <> 'skipped'
          AND pc.id = ANY(ids)),
    runs AS MATERIALIZED (  -- the latest classification of each version
        SELECT DISTINCT ON (r.version_id) r.version_id, r.properties, r.entities
        FROM classification_runs r
        WHERE r.version_id IN (SELECT att.active_version_id FROM att)
        ORDER BY r.version_id, r.id DESC),
    snd AS (
        SELECT DISTINCT ON (cp.communication_id) cp.communication_id, p.email_normalized
        FROM communication_participants cp JOIN participants p ON p.id = cp.participant_id
        WHERE cp.role = 'from' AND cp.communication_id IN (SELECT att.id FROM att)
        ORDER BY cp.communication_id)
    SELECT att.id, att.corpus_id, att.occurred_at, att.title, mb.primary_smtp_address,
           snd.email_normalized, em.internet_message_id,
           coalesce(r.properties, '{}'), coalesce(r.entities, '{}'),
           coalesce(att.sha256,
                    coalesce(em.internet_message_id, att.id::text) || '/' || coalesce(att.name, '')),
           left(encode(sha256(convert_to(att.native_attachment_id, 'UTF8')), 'hex'), 16),
           att.name, att.content_type, att.size_bytes, att.extraction_status, att.sha256,
           att.stored
    FROM att
    JOIN email_messages em ON em.communication_id = att.id
    JOIN email_mailboxes mb ON mb.scope_id = em.mailbox_scope_id
    LEFT JOIN runs r ON r.version_id = att.active_version_id
    LEFT JOIN snd ON snd.communication_id = att.id;
END
$$;

REVOKE ALL ON FUNCTION published_files_named(timestamptz, timestamptz, text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION published_files_named(timestamptz, timestamptz, text) TO ci_search;
