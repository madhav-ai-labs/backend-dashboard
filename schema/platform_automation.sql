-- ---------------------------------------------------------------------------
-- The clock, made visible and controllable.
--
-- Apply with the other files in this folder. Re-runnable.
--
-- Depends on: nothing. `orchestration/maintenance.py` degrades to not
-- recording when these tables are absent, exactly as it behaved before.
-- ---------------------------------------------------------------------------
--
-- THERE IS NO AUTOMATION ENGINE HERE, AND THAT IS DELIBERATE.
--
-- An automation is one of the named steps in `orchestration/maintenance.py::
-- STEPS`, declared in Python and reviewed like any other code. This file adds
-- no way to define a new one, no schedule expression, no condition language
-- and no action language. A rule engine that can be authored through an admin
-- screen is arbitrary code execution with a nicer name, and running arbitrary
-- code is the thing this product is not allowed to offer.
--
-- So what was actually missing was not an engine. It was the record.
-- `run_once()` returned a summary to whoever called it and persisted nothing,
-- which means nobody could answer "did the retention sweep run last night",
-- "has the privacy deadline step ever failed", or "what did it do". A step
-- that threw was logged and swallowed, and the error reached a log file and
-- no screen.
--
-- These two tables are that record, plus one real control: a step can be
-- turned off, by somebody who has to say why, and `run_once()` reads it.

-- ---------------------------------------------------------------------------
-- What ran, and what it did
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS automation_runs (
    id              BIGSERIAL PRIMARY KEY,
    run_uid         UUID NOT NULL DEFAULT gen_random_uuid(),

    -- The step's name from `STEPS`. Not a foreign key: the authoritative list
    -- is the code, and a step removed from the code must not take its history
    -- with it.
    step            TEXT NOT NULL,

    -- `pass` is one id shared by every step in a single maintenance pass, so
    -- the fourteen rows of one tick can be read together.
    pass_uid        UUID NOT NULL,

    -- Who asked. `schedule` is the clock; `manual` is somebody pressing the
    -- button, which needs approval and step-up.
    trigger         TEXT NOT NULL DEFAULT 'schedule'
                    CONSTRAINT automation_run_trigger
                    CHECK (trigger IN ('schedule', 'manual')),
    actor_id        BIGINT REFERENCES app_users(id) ON DELETE SET NULL,

    outcome         TEXT NOT NULL
                    CONSTRAINT automation_run_outcome
                    CHECK (outcome IN ('ok', 'error', 'disabled')),
    -- What the step returned, as it returned it. These summaries are counts
    -- and names of steps -- never a customer's work -- and the leakage suite
    -- holds the surface that reads them to that.
    summary         JSONB,
    -- The exception's type only. Its text can carry whatever was being
    -- processed, and this row is read on a screen.
    error_type      TEXT,

    started_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    finished_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    duration_ms     INTEGER,

    CONSTRAINT automation_run_error_is_named
        CHECK ((outcome = 'error') = (error_type IS NOT NULL)),
    CONSTRAINT automation_run_finished_after_started
        CHECK (finished_at >= started_at)
);
CREATE UNIQUE INDEX IF NOT EXISTS automation_runs_uid_idx ON automation_runs (run_uid);
CREATE INDEX IF NOT EXISTS automation_runs_step_idx
    ON automation_runs (step, started_at DESC);
CREATE INDEX IF NOT EXISTS automation_runs_pass_idx ON automation_runs (pass_uid);
-- Failures are what somebody goes looking for.
CREATE INDEX IF NOT EXISTS automation_runs_failed_idx
    ON automation_runs (started_at DESC) WHERE outcome = 'error';

-- A run is a record of something that happened.
CREATE OR REPLACE FUNCTION fn_automation_runs_immutable() RETURNS TRIGGER AS $fn$
BEGIN
    IF TG_OP = 'UPDATE' THEN
        -- The key releasing an erased account, and nothing else.
        IF OLD.actor_id IS NOT NULL AND NEW.actor_id IS NULL
           AND to_jsonb(NEW) - 'actor_id' = to_jsonb(OLD) - 'actor_id' THEN
            RETURN NEW;
        END IF;
        RAISE EXCEPTION 'automation_runs is append-only';
    END IF;
    RETURN OLD;
END;
$fn$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_automation_runs_immutable ON automation_runs;
CREATE TRIGGER trg_automation_runs_immutable
    BEFORE UPDATE ON automation_runs
    FOR EACH ROW EXECUTE FUNCTION fn_automation_runs_immutable();

-- ---------------------------------------------------------------------------
-- The one control
-- ---------------------------------------------------------------------------
-- A step that is off, and the reason it is off. A row exists only for a step
-- somebody has touched; a step with no row is enabled, which is the default
-- the code has always had.
CREATE TABLE IF NOT EXISTS automation_controls (
    step            TEXT PRIMARY KEY,
    enabled         BOOLEAN NOT NULL DEFAULT TRUE,
    -- Required when disabling: a sweep that is off for a forgotten reason is
    -- how a retention obligation quietly stops being met.
    reason          TEXT,
    changed_by      BIGINT REFERENCES app_users(id) ON DELETE SET NULL,
    changed_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),

    CONSTRAINT automation_control_disable_is_reasoned
        CHECK (enabled OR length(btrim(COALESCE(reason, ''))) >= 10)
);

-- How long a step may go without running before the Command Center calls it
-- late. One number for every step, because the clock runs them together.
INSERT INTO platform_settings (key, value) VALUES
    ('automation.late_after_hours', '36'::jsonb)
ON CONFLICT (key) DO NOTHING;
