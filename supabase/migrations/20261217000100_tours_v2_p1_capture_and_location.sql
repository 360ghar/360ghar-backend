-- =============================================================================
-- Tours v2 P1: capture sessions to scenes, capture frames in R2, map anchor
-- Migration: 20261217000100_tours_v2_p1_capture_and_location.sql
--
-- Additive. Nothing is dropped or renamed. Existing rows keep their values;
-- the new columns are NULL (or their default) on old rows.
--
-- - capture_sessions: capture_meta (client data: capture mode, lens, pose
--   source; at most 16 KB, checked in the API schema), processing (server
--   data of complete: stitch items and skipped waypoints), created_tour (the
--   session made its own draft tour; cancel deletes that tour when it has no
--   live scene left).
-- - capture_frames: r2_key (private R2 key of a capture_frame upload). The
--   service accepts exactly one of media_file_id, image_url and r2_key. There
--   is no CHECK on the source columns (as before).
-- - tour_locations: source (capture, exif or owner), accuracy_m and
--   heading_accuracy_deg. There is no unique index on tour_id: hosted rows can
--   hold more than one row per tour. The service keeps one row per tour.
-- =============================================================================

-- ---------------------------------------------------------------------------
-- Enum types
-- ---------------------------------------------------------------------------

DO $$ BEGIN
    CREATE TYPE tour_location_source AS ENUM (
        'capture',
        'exif',
        'owner'
    );
EXCEPTION
    WHEN duplicate_object THEN NULL;
END $$;

-- ---------------------------------------------------------------------------
-- capture_sessions
-- ---------------------------------------------------------------------------

ALTER TABLE capture_sessions ADD COLUMN IF NOT EXISTS capture_meta JSONB;
ALTER TABLE capture_sessions ADD COLUMN IF NOT EXISTS processing JSONB;
ALTER TABLE capture_sessions ADD COLUMN IF NOT EXISTS created_tour BOOLEAN NOT NULL DEFAULT false;

-- ---------------------------------------------------------------------------
-- capture_frames
-- ---------------------------------------------------------------------------

ALTER TABLE capture_frames ADD COLUMN IF NOT EXISTS r2_key VARCHAR(500);

-- ---------------------------------------------------------------------------
-- tour_locations
-- ---------------------------------------------------------------------------

ALTER TABLE tour_locations ADD COLUMN IF NOT EXISTS source tour_location_source;
ALTER TABLE tour_locations ADD COLUMN IF NOT EXISTS accuracy_m DOUBLE PRECISION;
ALTER TABLE tour_locations ADD COLUMN IF NOT EXISTS heading_accuracy_deg DOUBLE PRECISION;
