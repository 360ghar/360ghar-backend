-- An owner can replay a lost create or assembly response without a second charge.
-- Keep only digests and an opaque resource ID. Do not store the request body.
CREATE TABLE IF NOT EXISTS tour_request_keys (
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    scope VARCHAR(96) NOT NULL,
    key_hash VARCHAR(64) NOT NULL,
    request_hash VARCHAR(64) NOT NULL,
    resource_id VARCHAR(36) NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (user_id, scope, key_hash)
);

ALTER TABLE tour_request_keys ENABLE ROW LEVEL SECURITY;
