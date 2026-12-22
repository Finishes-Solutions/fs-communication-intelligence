-- One earlier search-only import per conversation source, chosen by an operator.
-- NULL keeps the original 30 days before activation.
SET search_path = ci, public;

ALTER TABLE conversation_sources
    ADD COLUMN history_since timestamptz,
    ADD COLUMN backfill_requested_at timestamptz,
    ADD CONSTRAINT conversation_backfill_window CHECK (
        (history_since IS NULL) = (backfill_requested_at IS NULL)
        AND (history_since IS NULL OR history_since < activated_at - interval '720 hours'));

GRANT UPDATE (history_since, backfill_requested_at) ON conversation_sources TO ci_operator;
