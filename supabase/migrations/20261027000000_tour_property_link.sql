-- =============================================================================
-- Virtual Tours – link a tour to a property listing
-- Migration: 20261027000000_tour_property_link.sql
--
-- Adds a nullable tours.property_id so a client (for example the VR app) can
-- find the tour that shows a listing. The owner sets it on tour create or
-- update. A property delete unlinks the tour (ON DELETE SET NULL); the tour
-- stays.
--
-- Additive. Existing tours have no link.
-- =============================================================================

ALTER TABLE tours
    ADD COLUMN IF NOT EXISTS property_id BIGINT REFERENCES properties(id) ON DELETE SET NULL;

CREATE INDEX IF NOT EXISTS idx_tours_property_id ON tours (property_id);
