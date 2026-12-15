-- 0042_own_copies_and_periods.sql
-- Two lookups that made every AI tool call slow (measured on the dev server,
-- 2026-12-15, E8ds_v5, 1.25 million emails). Same answers as before, found from
-- the small side. (0041 is left free for the meeting-capture branch.)
--
-- 1. own_copy_links: the Outlook link of a listed email is the link of the copy in
--    the reader's own mailbox. Asked of the published_* views, the planner built the
--    published state of every email to find it: 3 s on every list, thread and opened
--    email, and more than 40 s for a reader whose own mailbox holds copies. The
--    function goes from the listed emails to their Message-IDs, to the copies in
--    that one mailbox (both indexed), and checks only those for "published": 0.1 s.
--
-- 2. published_window for a period with both a start and an end. For a recent
--    period the planner multiplied "since" and "until" into an estimate of almost no
--    emails and compared the label lists row by row: 7 days took 17.8 s, 1.0 s
--    without the end date. For a period of up to 31 days the ids are read first
--    (published_ids), so the planner knows how many emails there are: 1.2 s. Longer
--    periods were estimated well and stay as they were.
--
-- Functions only, no table changes, so it applies in
-- seconds. Who may read what is unchanged: callers still apply their grants to the
-- rows published_window returns, and own_copy_links only returns a link into the
-- mailbox it is given, which is always the signed-in reader's own.

SET search_path = ci, public;

CREATE OR REPLACE FUNCTION own_copy_links(ids uuid[], address text)
RETURNS TABLE (communication_id uuid, source_url text)
LANGUAGE plpgsql STABLE SECURITY DEFINER
SET search_path = ci, public, pg_temp
-- Planned for the arrays given, so their sizes are known.
SET plan_cache_mode = force_custom_plan
AS $$
#variable_conflict use_column
DECLARE
    listed uuid[];
    message_ids text[];
    copies uuid[];
BEGIN
    -- The listed emails that are published, and their Message-IDs.
    listed := ARRAY(SELECT pc.id FROM published_communications pc WHERE pc.id = ANY(ids));
    message_ids := ARRAY(
        SELECT DISTINCT em.internet_message_id FROM email_messages em
        WHERE em.communication_id = ANY(listed) AND em.internet_message_id IS NOT NULL);
    -- The same messages in this one mailbox.
    copies := ARRAY(
        SELECT em.communication_id
        FROM email_messages em
        JOIN email_mailboxes mb ON mb.scope_id = em.mailbox_scope_id
        WHERE em.internet_message_id = ANY(message_ids)
          AND lower(mb.primary_smtp_address) = lower(address));
    IF cardinality(copies) = 0 THEN
        RETURN;
    END IF;
    RETURN QUERY
    WITH mine AS MATERIALIZED (
        SELECT em.internet_message_id, pc.source_url
        FROM published_communications pc
        JOIN email_messages em ON em.communication_id = pc.id
        WHERE pc.id = ANY(copies))
    SELECT em.communication_id, min(mine.source_url)
    FROM email_messages em
    JOIN mine ON mine.internet_message_id = em.internet_message_id
    WHERE em.communication_id = ANY(listed)
    GROUP BY em.communication_id;
END
$$;

REVOKE ALL ON FUNCTION own_copy_links(uuid[], text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION own_copy_links(uuid[], text) TO ci_search;

-- As in 0034, with the ids of a short period read first.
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
    pub AS MATERIALIZED (
        SELECT d.*, r.id AS run_id, r.disposition, r.summary, r.action_text, r.action_for,
               r.due_text, r.risk_text, r.properties, r.entities
        FROM dated d
        LEFT JOIN runs r ON r.version_id = d.active_version_id
        WHERE (property_like IS NULL OR EXISTS (
                SELECT 1 FROM unnest(r.properties || canonical_names('property', r.properties))
                    AS x(name)
                WHERE x.name ILIKE '%' || property_like || '%'))
          AND (entity_like IS NULL OR EXISTS (
                SELECT 1 FROM unnest(r.entities || canonical_names('organization', r.entities))
                    AS x(name)
                WHERE x.name ILIKE '%' || entity_like || '%'))),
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
