-- Each active generation belongs to exactly one tour. The private manifest is server-only.
ALTER TABLE tours ADD COLUMN IF NOT EXISTS generated_media jsonb;
ALTER TABLE tours ADD COLUMN IF NOT EXISTS release_generation varchar(36);
ALTER TABLE tours ADD COLUMN IF NOT EXISTS release_manifest jsonb;
ALTER TABLE tours ADD COLUMN IF NOT EXISTS reviewed_digest varchar(64);

CREATE TABLE IF NOT EXISTS tour_share_links (
    id varchar(36) PRIMARY KEY,
    tour_id varchar(36) NOT NULL REFERENCES tours(id) ON DELETE CASCADE,
    code varchar(32) NOT NULL UNIQUE,
    request_id varchar(36) NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    revoked_at timestamptz
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_tour_share_request ON tour_share_links(tour_id, request_id);
CREATE TABLE IF NOT EXISTS tour_share_opens (
    link_id varchar(36) NOT NULL REFERENCES tour_share_links(id) ON DELETE CASCADE,
    session_digest varchar(64) NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (link_id, session_digest)
);
ALTER TABLE tour_share_links ENABLE ROW LEVEL SECURITY;
ALTER TABLE tour_share_opens ENABLE ROW LEVEL SECURITY;

-- Keep a durable retry signal even after the final copied scene is removed.
ALTER TABLE tours ADD COLUMN IF NOT EXISTS purge_recheck_at timestamptz;
CREATE INDEX IF NOT EXISTS idx_tours_purge_recheck ON tours(purge_recheck_at)
WHERE purge_recheck_at IS NOT NULL;
-- Include skips recorded before this rollout. The worker rechecks job state.
UPDATE tours t SET purge_recheck_at=now()
WHERE deleted_at IS NOT NULL AND purge_recheck_at IS NULL AND EXISTS (
    SELECT 1 FROM ai_jobs j WHERE j.tour_id=t.id AND j.job_type='tour_media_purge'
    AND (j.result->>'r2_skipped_reason'='referenced_by_live_tour'
        OR j.result->>'cloudinary_skipped_reason'='referenced_by_live_tour')
);
