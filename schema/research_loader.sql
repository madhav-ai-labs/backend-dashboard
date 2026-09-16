-- Research Mode Progressive Loader — what opening a judgment did.
--
-- The jobs themselves are ordinary `orch_jobs` rows (operation research.generate,
-- dedupe key research:{case_uid}:{preset}); queue time, generation time, retries,
-- model and outcome are already recorded there. This table holds only what no job
-- row can: that a case was OPENED and how much of it the archive already had, and
-- what a click on a preset turned into (ready · attached · promoted · created).
--
-- Idempotent: safe to run repeatedly.
CREATE TABLE IF NOT EXISTS research_load_events (
    id               BIGSERIAL PRIMARY KEY,
    kind             TEXT NOT NULL CHECK (kind IN ('open', 'request')),
    case_uid         TEXT NOT NULL,
    preset           TEXT,
    organization_id  BIGINT,
    user_id          BIGINT,
    -- open:    full_hit | partial | miss
    -- request: ready | attached | promoted | created | refused
    outcome          TEXT NOT NULL,
    -- click | refresh | refresh_all | retry (requests); null for opens
    reason           TEXT,
    ready_count      SMALLINT,
    stale_count      SMALLINT,
    enqueued_count   SMALLINT,
    detail           JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_research_load_events_recent ON research_load_events (created_at DESC);
CREATE INDEX IF NOT EXISTS idx_research_load_events_case ON research_load_events (case_uid, created_at DESC);

-- The loader's status query reads the newest research.generate job per preset of
-- one case, finished or not.
CREATE INDEX IF NOT EXISTS idx_orch_jobs_case_operation ON orch_jobs (case_uid, operation, id DESC)
    WHERE case_uid IS NOT NULL;
