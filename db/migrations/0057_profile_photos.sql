-- Small Microsoft 365 profile photos, so the console can show faces beside staff mail
-- and messages. Display only: nothing here grants access to a communication.
SET search_path = ci, public;

CREATE TABLE profile_photos (
    user_id text PRIMARY KEY,
    image bytea CHECK (octet_length(image) <= 100000),
    media_type text CHECK (media_type IN ('image/jpeg', 'image/png')),
    checked_at timestamptz NOT NULL DEFAULT now(),
    CHECK ((image IS NULL) = (media_type IS NULL))
);

-- Every address of the account, lowercase, and phone digits for Dialpad staff lines.
CREATE TABLE profile_photo_addresses (
    address text PRIMARY KEY CHECK (address = lower(address)),
    user_id text NOT NULL REFERENCES profile_photos ON DELETE CASCADE
);
CREATE INDEX profile_photo_addresses_user ON profile_photo_addresses (user_id);

GRANT SELECT, INSERT, UPDATE, DELETE ON profile_photos, profile_photo_addresses TO ci_ingest;
GRANT SELECT ON profile_photos, profile_photo_addresses TO ci_search;
