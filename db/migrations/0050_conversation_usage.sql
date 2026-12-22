-- Meter completed conversation processing alongside the existing email runs.
SET search_path = ci, public;
ALTER TABLE ai_usage DROP CONSTRAINT ai_usage_source_check,
    ADD CONSTRAINT ai_usage_source_check CHECK (
        source IN ('processing', 'cli', 'lab', 'teams', 'dialpad', 'fireflies')
    );
