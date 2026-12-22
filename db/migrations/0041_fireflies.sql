-- 0041_fireflies.sql
-- Fireflies meetings, capture only (ADR-022). A Fireflies user is a capture
-- scope (scope_kind 'fireflies_user'), like a mailbox: a meeting is captured
-- when its organizer or host is an approved, non-excluded Fireflies user.
-- Meetings are stored in the shared tables (communications kind 'meeting',
-- transcript_segments) and stay in processing_state 'fetched': nothing here
-- screens, embeds or publishes them, and no reader can see them yet.

SET search_path = ci, public;

-- The Fireflies users the API key can list. Addresses are not evidence content.
CREATE TABLE fireflies_users (
    scope_id          uuid PRIMARY KEY REFERENCES source_scopes(id) ON DELETE CASCADE,
    user_id           text NOT NULL,
    email             text NOT NULL CHECK (email = lower(email)),
    display_name      text,
    is_admin          boolean NOT NULL DEFAULT false,
    last_inventory_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX fireflies_users_email ON fireflies_users (email);

-- The summary Fireflies writes for a meeting: provider text, never a decision.
ALTER TABLE version_texts DROP CONSTRAINT version_texts_text_kind_check;
ALTER TABLE version_texts ADD CONSTRAINT version_texts_text_kind_check
    CHECK (text_kind IN ('email_body', 'attachment', 'provider_summary'));

GRANT SELECT, INSERT, UPDATE ON fireflies_users TO ci_ingest;
GRANT SELECT ON fireflies_users TO ci_operator;
