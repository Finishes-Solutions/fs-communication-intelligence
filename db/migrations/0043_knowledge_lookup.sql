-- 0043_knowledge_lookup.sql
-- Looking a name up in Knowledge took about 20 s on the dev server (2026-12-15:
-- 4.8 million mentions, 118,000 entries), whatever the name: the query read every
-- published mention and only then compared the names.
--
-- kg_spellings lists each way an entry was written, once (about 160,000 rows there).
-- published_kg_mentions_matching(q, kinds, since) finds the entries whose spelling,
-- key (address) or display name contains `q` in that small list, then returns their
-- published mentions through published_kg_mentions_of (0022): the same rows, filtered
-- the same way, for every entry that could match. The caller applies authorization and
-- then the name match to those rows as before (ci_retrieval.knowledge), so an entry
-- still needs a matching mention the reader may see.
--
-- kg_spellings is only a superset: a spelling stays after its last mention is deleted
-- (it then finds no mentions), as kg_entities keeps a name. No role reads it directly.
--
-- CREATE TRIGGER waits for running inserts into kg_mentions (processing); lock_timeout
-- makes the migration fail cleanly instead of stalling processing.

SET search_path = ci, public;
SET LOCAL lock_timeout = '30s';

CREATE TABLE kg_spellings (
    entity_id bigint NOT NULL REFERENCES kg_entities(id) ON DELETE CASCADE,
    written   text NOT NULL
);
CREATE INDEX kg_spellings_entity ON kg_spellings (entity_id);

-- No unique constraint: two processing workers adding the same new spelling would wait
-- for each other (and could deadlock). A rare duplicate row changes nothing.
CREATE FUNCTION kg_spellings_add() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = ci, public, pg_temp
AS $fn$
BEGIN
    INSERT INTO kg_spellings (entity_id, written)
    SELECT DISTINCT n.entity_id, n.written
    FROM new_rows n
    WHERE NOT EXISTS (SELECT 1 FROM kg_spellings s
                      WHERE s.entity_id = n.entity_id AND s.written = n.written);
    RETURN NULL;
END
$fn$;

-- The trigger first: its lock keeps new mentions out until this commits, so none is missed.
CREATE TRIGGER kg_mentions_spellings AFTER INSERT ON kg_mentions
    REFERENCING NEW TABLE AS new_rows
    FOR EACH STATEMENT EXECUTE FUNCTION kg_spellings_add();

INSERT INTO kg_spellings (entity_id, written)
SELECT DISTINCT entity_id, written FROM kg_mentions;
ANALYZE kg_spellings;

-- `q` is an ILIKE pattern body: wildcards already escaped by the caller. ROWS: with the
-- default guess of 1,000 the caller's query compared every mention with every matching
-- entry one by one ("waller" among properties: 36 s, of which 7 s was this function).
CREATE FUNCTION published_kg_mentions_matching(
    q text, kinds text[] DEFAULT NULL, since timestamptz DEFAULT NULL)
RETURNS TABLE (communication_id uuid, corpus_id uuid, occurred_at timestamptz,
               entity_id bigint, kind text, key text, name_override text,
               detail_override text, written text, detail text, msg text)
LANGUAGE plpgsql STABLE SECURITY DEFINER ROWS 200000
SET search_path = ci, public, pg_temp
AS $fn$
DECLARE
    roots bigint[];
BEGIN
    roots := ARRAY(
        SELECT DISTINCT v.entity_id
        FROM kg_visible_entities v
        JOIN kg_entities r ON r.id = v.entity_id
        WHERE (kinds IS NULL OR r.kind = ANY(kinds))
          AND (r.key ILIKE '%' || q || '%'
               OR r.name_override ILIKE '%' || q || '%'
               OR v.id IN (SELECT s.entity_id FROM kg_spellings s
                           WHERE s.written ILIKE '%' || q || '%')));
    RETURN QUERY SELECT * FROM published_kg_mentions_of(roots, NULL, kinds, since);
END
$fn$;

REVOKE ALL ON kg_spellings FROM PUBLIC;
REVOKE ALL ON FUNCTION kg_spellings_add(),
    published_kg_mentions_matching(text, text[], timestamptz) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION published_kg_mentions_matching(text, text[], timestamptz) TO ci_search;
