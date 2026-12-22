-- =============================================================================
-- Tours v2 job queue columns and tour credits (WS0)
-- Migration: 20261216000100_tours_v2_queue_and_credits.sql
--
-- Additive. Nothing is dropped or renamed.
--
-- - ai_jobs becomes a durable queue: queue, payload, input_ref, attempts,
--   max_attempts, run_after, lease, heartbeat, worker id, external (GPU) id,
--   credit cost and GPU cost.
--   payload stays NULL on rows written before this migration. The worker
--   never runs a row without a payload (legacy rows).
-- - tour_entitlements: the credit tier and monthly grant of a user.
-- - ai_credit_ledger: one row per credit change (monthly grant, reserve,
--   refund, admin adjust). The balance is SUM(delta) in the current period.
--
-- The backend reads and writes the new tables with its own connection. RLS
-- is on and there are no policies.
-- =============================================================================

-- ---------------------------------------------------------------------------
-- Enum types
-- ---------------------------------------------------------------------------

DO $$ BEGIN
    CREATE TYPE ai_job_queue AS ENUM (
        'cpu',
        'gpu'
    );
EXCEPTION
    WHEN duplicate_object THEN NULL;
END $$;

DO $$ BEGIN
    CREATE TYPE tour_tier AS ENUM (
        'free',
        'agent',
        'builder',
        'team'
    );
EXCEPTION
    WHEN duplicate_object THEN NULL;
END $$;

DO $$ BEGIN
    CREATE TYPE credit_ledger_reason AS ENUM (
        'monthly_grant',
        'reserve',
        'refund',
        'adjust'
    );
EXCEPTION
    WHEN duplicate_object THEN NULL;
END $$;

-- ---------------------------------------------------------------------------
-- ai_jobs queue columns
-- ---------------------------------------------------------------------------

ALTER TABLE ai_jobs ADD COLUMN IF NOT EXISTS queue ai_job_queue NOT NULL DEFAULT 'cpu';
ALTER TABLE ai_jobs ADD COLUMN IF NOT EXISTS payload JSONB;
ALTER TABLE ai_jobs ADD COLUMN IF NOT EXISTS input_ref VARCHAR(500);
ALTER TABLE ai_jobs ADD COLUMN IF NOT EXISTS attempts INTEGER NOT NULL DEFAULT 0;
ALTER TABLE ai_jobs ADD COLUMN IF NOT EXISTS max_attempts INTEGER NOT NULL DEFAULT 3;
ALTER TABLE ai_jobs ADD COLUMN IF NOT EXISTS run_after TIMESTAMPTZ NOT NULL DEFAULT NOW();
ALTER TABLE ai_jobs ADD COLUMN IF NOT EXISTS lease_until TIMESTAMPTZ;
ALTER TABLE ai_jobs ADD COLUMN IF NOT EXISTS heartbeat_at TIMESTAMPTZ;
ALTER TABLE ai_jobs ADD COLUMN IF NOT EXISTS locked_by VARCHAR(64);
ALTER TABLE ai_jobs ADD COLUMN IF NOT EXISTS external_id VARCHAR(128);
ALTER TABLE ai_jobs ADD COLUMN IF NOT EXISTS cost_credits INTEGER NOT NULL DEFAULT 0;
ALTER TABLE ai_jobs ADD COLUMN IF NOT EXISTS gpu_seconds DOUBLE PRECISION;
ALTER TABLE ai_jobs ADD COLUMN IF NOT EXISTS gpu_cost_usd NUMERIC(10, 4);

-- The claim query: pending rows of a queue whose run_after has passed.
CREATE INDEX IF NOT EXISTS idx_ai_jobs_claim
    ON ai_jobs (queue, run_after)
    WHERE status = 'pending';

-- Recovery: processing rows whose lease has expired.
CREATE INDEX IF NOT EXISTS idx_ai_jobs_lease
    ON ai_jobs (lease_until)
    WHERE status = 'processing';

-- Admin job list by type and time.
CREATE INDEX IF NOT EXISTS idx_ai_jobs_type_created
    ON ai_jobs (job_type, created_at);

-- ---------------------------------------------------------------------------
-- tour_entitlements: one row per user, created lazily.
-- monthly_grant NULL means the tier default. granted_by is set when an admin
-- sets the tier; otherwise the tier follows the user's role.
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS tour_entitlements (
    user_id         INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    tier            tour_tier NOT NULL,
    monthly_grant   INTEGER,
    granted_by      INTEGER REFERENCES users(id) ON DELETE SET NULL,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- ---------------------------------------------------------------------------
-- ai_credit_ledger: period is the UTC month 'YYYY-MM'.
-- One monthly_grant row per user and period. One reserve and one refund row
-- per job at most.
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS ai_credit_ledger (
    id              BIGSERIAL PRIMARY KEY,
    user_id         INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    delta           INTEGER NOT NULL,
    reason          credit_ledger_reason NOT NULL,
    period          VARCHAR(7) NOT NULL,
    job_id          VARCHAR(36) REFERENCES ai_jobs(id) ON DELETE SET NULL,
    note            TEXT,
    created_by      INTEGER REFERENCES users(id) ON DELETE SET NULL,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_ai_credit_ledger_user_period
    ON ai_credit_ledger (user_id, period);

CREATE UNIQUE INDEX IF NOT EXISTS uq_ai_credit_ledger_monthly_grant
    ON ai_credit_ledger (user_id, period)
    WHERE reason = 'monthly_grant';

CREATE UNIQUE INDEX IF NOT EXISTS uq_ai_credit_ledger_job_reason
    ON ai_credit_ledger (job_id, reason)
    WHERE job_id IS NOT NULL;

-- ---------------------------------------------------------------------------
-- Row Level Security: backend-only tables (no policies).
-- ---------------------------------------------------------------------------

ALTER TABLE tour_entitlements ENABLE ROW LEVEL SECURITY;
ALTER TABLE ai_credit_ledger ENABLE ROW LEVEL SECURITY;

-- ---------------------------------------------------------------------------
-- updated_at trigger (reuse the helper if present)
-- ---------------------------------------------------------------------------

CREATE OR REPLACE FUNCTION update_updated_at_column()
RETURNS TRIGGER LANGUAGE plpgsql AS $$
BEGIN
    NEW.updated_at = NOW();
    RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS trg_tour_entitlements_updated_at ON tour_entitlements;
CREATE TRIGGER trg_tour_entitlements_updated_at
    BEFORE UPDATE ON tour_entitlements
    FOR EACH ROW
    EXECUTE FUNCTION update_updated_at_column();
