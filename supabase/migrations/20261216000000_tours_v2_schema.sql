-- =============================================================================
-- Tours v2 schema (WS0)
-- Migration: 20261216000000_tours_v2_schema.sql
--
-- Additive. Nothing is dropped or renamed. Existing rows keep their values;
-- the new columns are NULL (or their default) on old rows.
--
-- - scenes: metric position, heading, floor, room key, assets JSON,
--   provenance and capture metadata.
-- - tours: source mode, random storage prefix, moderation state.
-- - hotspots: auto_source (who placed the hotspot).
-- - tour_locations: heading_deg.
-- - New tables tour_worlds (3D worlds) and plan_models (metric plans).
--
-- The backend reads and writes these tables with its own connection. RLS is
-- on and there are no policies, so the anon and authenticated roles cannot
-- read them directly.
-- =============================================================================

-- ---------------------------------------------------------------------------
-- Enum types
-- ---------------------------------------------------------------------------

DO $$ BEGIN
    CREATE TYPE scene_provenance AS ENUM (
        'camera_360',
        'phone_stitch',
        'rendered_from_plan',
        'video_keyframe',
        'ai_edited',
        'ai_generated'
    );
EXCEPTION
    WHEN duplicate_object THEN NULL;
END $$;

DO $$ BEGIN
    CREATE TYPE tour_source_mode AS ENUM (
        'capture',
        'upload',
        'video',
        'floor_plan',
        'mixed',
        'map'
    );
EXCEPTION
    WHEN duplicate_object THEN NULL;
END $$;

DO $$ BEGIN
    CREATE TYPE tour_moderation_status AS ENUM (
        'none',
        'flagged',
        'approved',
        'rejected'
    );
EXCEPTION
    WHEN duplicate_object THEN NULL;
END $$;

DO $$ BEGIN
    CREATE TYPE hotspot_auto_source AS ENUM (
        'geometry',
        'llm',
        'manual'
    );
EXCEPTION
    WHEN duplicate_object THEN NULL;
END $$;

DO $$ BEGIN
    CREATE TYPE tour_world_kind AS ENUM (
        'splat',
        'mesh',
        'dollhouse',
        'massing',
        'exterior'
    );
EXCEPTION
    WHEN duplicate_object THEN NULL;
END $$;

DO $$ BEGIN
    CREATE TYPE tour_world_format AS ENUM (
        'sog',
        'spz',
        'rad',
        'glb'
    );
EXCEPTION
    WHEN duplicate_object THEN NULL;
END $$;

DO $$ BEGIN
    CREATE TYPE tour_world_status AS ENUM (
        'pending',
        'processing',
        'ready',
        'failed'
    );
EXCEPTION
    WHEN duplicate_object THEN NULL;
END $$;

DO $$ BEGIN
    CREATE TYPE tour_world_provenance AS ENUM (
        'video_capture',
        'rendered_from_plan',
        'map_data',
        'ai_generated',
        'uploaded'
    );
EXCEPTION
    WHEN duplicate_object THEN NULL;
END $$;

DO $$ BEGIN
    CREATE TYPE plan_model_source AS ENUM (
        'image',
        'roomplan',
        'video'
    );
EXCEPTION
    WHEN duplicate_object THEN NULL;
END $$;

-- ---------------------------------------------------------------------------
-- scenes
-- position_m is {x, y, z, estimated} in metres (+y up, origin = first scene).
-- assets holds original / web / vr / tiles / depth_url / fill_mask_url /
-- variants. capture_meta is a free JSON object of at most 16 KB (the API
-- checks the size).
-- ---------------------------------------------------------------------------

ALTER TABLE scenes ADD COLUMN IF NOT EXISTS position_m JSONB;
ALTER TABLE scenes ADD COLUMN IF NOT EXISTS heading_deg DOUBLE PRECISION;
ALTER TABLE scenes ADD COLUMN IF NOT EXISTS floor_index INTEGER;
ALTER TABLE scenes ADD COLUMN IF NOT EXISTS room_key VARCHAR(64);
ALTER TABLE scenes ADD COLUMN IF NOT EXISTS assets JSONB;
ALTER TABLE scenes ADD COLUMN IF NOT EXISTS provenance scene_provenance;
ALTER TABLE scenes ADD COLUMN IF NOT EXISTS capture_meta JSONB;

-- ---------------------------------------------------------------------------
-- tours
-- storage_prefix is a random 24-hex-character key prefix for R2. It is set
-- once, on the first upload or GPU job, and never changes.
-- moderated_by is a second FK to users; the ORM names user_id explicitly on
-- Tour.user and User.tours.
-- ---------------------------------------------------------------------------

ALTER TABLE tours ADD COLUMN IF NOT EXISTS source_mode tour_source_mode;
ALTER TABLE tours ADD COLUMN IF NOT EXISTS storage_prefix VARCHAR(32);
ALTER TABLE tours
    ADD COLUMN IF NOT EXISTS moderation_status tour_moderation_status NOT NULL DEFAULT 'none';
ALTER TABLE tours ADD COLUMN IF NOT EXISTS moderation_note TEXT;
ALTER TABLE tours
    ADD COLUMN IF NOT EXISTS moderated_by INTEGER REFERENCES users(id) ON DELETE SET NULL;
ALTER TABLE tours ADD COLUMN IF NOT EXISTS moderated_at TIMESTAMPTZ;

CREATE UNIQUE INDEX IF NOT EXISTS idx_tours_storage_prefix
    ON tours (storage_prefix)
    WHERE storage_prefix IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_tours_moderation_flagged
    ON tours (moderation_status)
    WHERE moderation_status = 'flagged';

-- ---------------------------------------------------------------------------
-- hotspots, tour_locations
-- auto_source is NULL on rows written before this migration (unknown).
-- ---------------------------------------------------------------------------

ALTER TABLE hotspots ADD COLUMN IF NOT EXISTS auto_source hotspot_auto_source;
ALTER TABLE tour_locations ADD COLUMN IF NOT EXISTS heading_deg DOUBLE PRECISION;

-- ---------------------------------------------------------------------------
-- tour_worlds: 3D worlds (splat, mesh, dollhouse, massing, exterior)
-- transform_4x4 is 16 numbers, row-major. geo_anchor is
-- {lat, lng, alt_m, heading_deg}.
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS tour_worlds (
    id              VARCHAR(36) PRIMARY KEY,
    tour_id         VARCHAR(36) NOT NULL REFERENCES tours(id) ON DELETE CASCADE,
    kind            tour_world_kind NOT NULL,
    format          tour_world_format NOT NULL,
    url             VARCHAR(500),
    transform_4x4   JSONB,
    geo_anchor      JSONB,
    splat_count     INTEGER,
    provenance      tour_world_provenance NOT NULL,
    status          tour_world_status NOT NULL DEFAULT 'pending',
    job_id          VARCHAR(36) REFERENCES ai_jobs(id) ON DELETE SET NULL,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_tour_worlds_tour_id
    ON tour_worlds (tour_id);

-- ---------------------------------------------------------------------------
-- plan_models: metric plan JSON (walls, openings, rooms in metres), one per
-- tour floor. A person confirms it (verified) in the editor.
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS plan_models (
    id              VARCHAR(36) PRIMARY KEY,
    tour_id         VARCHAR(36) NOT NULL REFERENCES tours(id) ON DELETE CASCADE,
    floor_index     INTEGER NOT NULL DEFAULT 0,
    floor_plan_id   VARCHAR(36) REFERENCES floor_plans(id) ON DELETE SET NULL,
    source          plan_model_source NOT NULL,
    plan            JSONB NOT NULL,
    verified        BOOLEAN NOT NULL DEFAULT false,
    verified_by     INTEGER REFERENCES users(id) ON DELETE SET NULL,
    verified_at     TIMESTAMPTZ,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT uq_plan_models_tour_floor UNIQUE (tour_id, floor_index)
);

-- ---------------------------------------------------------------------------
-- Row Level Security: backend-only tables (no policies).
-- ---------------------------------------------------------------------------

ALTER TABLE tour_worlds ENABLE ROW LEVEL SECURITY;
ALTER TABLE plan_models ENABLE ROW LEVEL SECURITY;

-- ---------------------------------------------------------------------------
-- updated_at triggers (reuse the helper if present)
-- ---------------------------------------------------------------------------

CREATE OR REPLACE FUNCTION update_updated_at_column()
RETURNS TRIGGER LANGUAGE plpgsql AS $$
BEGIN
    NEW.updated_at = NOW();
    RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS trg_tour_worlds_updated_at ON tour_worlds;
CREATE TRIGGER trg_tour_worlds_updated_at
    BEFORE UPDATE ON tour_worlds
    FOR EACH ROW
    EXECUTE FUNCTION update_updated_at_column();

DROP TRIGGER IF EXISTS trg_plan_models_updated_at ON plan_models;
CREATE TRIGGER trg_plan_models_updated_at
    BEFORE UPDATE ON plan_models
    FOR EACH ROW
    EXECUTE FUNCTION update_updated_at_column();
