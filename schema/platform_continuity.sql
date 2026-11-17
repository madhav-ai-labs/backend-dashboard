-- ---------------------------------------------------------------------------
-- Continuity: what we promise, whether we met it, and what we have a copy of.
--
-- Apply with the other files in this folder. Re-runnable.
--
-- Depends on: nothing.
-- ---------------------------------------------------------------------------
--
-- THE HONESTY PROBLEM THIS FILE IS SHAPED BY.
--
-- There is no backup infrastructure in this repository. Nothing takes a copy
-- of the database, nothing stores one, and nothing restores one. A Command
-- Center page showing a recovery point objective would therefore be showing a
-- number somebody made up, and the specifications say in as many words: do not
-- invent values.
--
-- So the two halves of this file are deliberately different in kind.
--
-- **Objectives are measured.** A `service_objectives` row names one of a short
-- list of metrics this system can actually compute from `orch_jobs`, and the
-- service refuses to record an objective over anything else. That refusal is
-- the guarantee: there is no way to write down a promise nobody can check.
--
-- **Backups are a register.** A `backup_records` row is somebody — or real
-- infrastructure through the API — saying "a copy was taken, here, then". The
-- time since the last successful one is derived from those records and from
-- nothing else, so with an empty table the answer is "not known", never zero
-- and never a target. `recorded_by` and `source` are on every row because a
-- figure entered by hand and a figure reported by a backup system are worth
-- different amounts, and a reader should not have to guess which this is.

-- ---------------------------------------------------------------------------
-- Objectives
-- ---------------------------------------------------------------------------
-- A promise about the service, written down so it can be checked.
--
-- `metric` is constrained to the three things measurable from the job records
-- this system already keeps. Widening it means writing the query that measures
-- the new one first — which is the right order, and the reason the CHECK is
-- here rather than in Python alone.
CREATE TABLE IF NOT EXISTS service_objectives (
    id              BIGSERIAL PRIMARY KEY,
    objective_uid   UUID NOT NULL DEFAULT gen_random_uuid(),

    name            TEXT NOT NULL,
    metric          TEXT NOT NULL
                    CONSTRAINT objective_metric_is_measurable
                    CHECK (metric IN ('job_success_rate',
                                      'job_latency_p95_seconds',
                                      'queue_wait_p95_seconds')),
    -- One operation, or every operation when NULL. Named rather than a
    -- pattern: an objective over a wildcard is an objective nobody owns.
    operation       TEXT,

    target          NUMERIC NOT NULL,
    -- Whether higher is better. A success rate is `at_least`; a latency is
    -- `at_most`. Stored rather than inferred from the metric name, because
    -- inferring it is the kind of cleverness that reads a new metric backwards.
    comparison      TEXT NOT NULL
                    CONSTRAINT objective_comparison
                    CHECK (comparison IN ('at_least', 'at_most')),
    -- The window the measurement covers. Bounded, because an objective over a
    -- year of data is not an objective, it is a historical note.
    window_days     INTEGER NOT NULL DEFAULT 30
                    CONSTRAINT objective_window
                    CHECK (window_days BETWEEN 1 AND 90),
    -- A sample floor. Below it the objective reports "not enough data" rather
    -- than a figure: a 100 per cent success rate over three jobs is not a
    -- measurement, and showing it as one is how a dashboard starts lying.
    minimum_samples INTEGER NOT NULL DEFAULT 20
                    CONSTRAINT objective_minimum_samples CHECK (minimum_samples >= 1),

    enabled         BOOLEAN NOT NULL DEFAULT TRUE,
    notes           TEXT,
    created_by      BIGINT REFERENCES app_users(id) ON DELETE SET NULL,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),

    CONSTRAINT objective_named CHECK (length(btrim(name)) >= 8),
    CONSTRAINT objective_target_positive CHECK (target >= 0)
);
CREATE UNIQUE INDEX IF NOT EXISTS service_objectives_uid_idx ON service_objectives (objective_uid);
-- One objective per metric per scope. Two objectives over the same thing would
-- disagree, and whichever a screen happened to read would become the answer.
CREATE UNIQUE INDEX IF NOT EXISTS service_objectives_scope_idx
    ON service_objectives (metric, COALESCE(operation, '*'));

-- What a measurement found, kept so a trend exists. Measuring on read is
-- always current and can never answer "did we meet it last month", which is the
-- question an objective is written for.
CREATE TABLE IF NOT EXISTS objective_measurements (
    id              BIGSERIAL PRIMARY KEY,
    objective_id    BIGINT NOT NULL REFERENCES service_objectives(id) ON DELETE CASCADE,
    measured_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    -- NULL when there was not enough data. Distinct from zero, which is a
    -- measurement, and the distinction is the whole point of the column being
    -- nullable.
    value           NUMERIC,
    sample_size     INTEGER NOT NULL DEFAULT 0,
    met             BOOLEAN,
    window_days     INTEGER NOT NULL,

    CONSTRAINT measurement_met_needs_a_value
        CHECK ((met IS NULL) = (value IS NULL))
);
CREATE INDEX IF NOT EXISTS objective_measurements_idx
    ON objective_measurements (objective_id, measured_at DESC);

CREATE OR REPLACE FUNCTION fn_objective_measurements_immutable() RETURNS TRIGGER AS $fn$
BEGIN
    IF TG_OP = 'UPDATE' THEN
        RAISE EXCEPTION 'objective_measurements is append-only';
    END IF;
    IF EXISTS (SELECT 1 FROM service_objectives WHERE id = OLD.objective_id) THEN
        RAISE EXCEPTION 'a measurement cannot be removed while its objective exists';
    END IF;
    RETURN OLD;
END;
$fn$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_objective_measurements_immutable ON objective_measurements;
CREATE TRIGGER trg_objective_measurements_immutable
    BEFORE UPDATE OR DELETE ON objective_measurements
    FOR EACH ROW EXECUTE FUNCTION fn_objective_measurements_immutable();

-- ---------------------------------------------------------------------------
-- The backup register
-- ---------------------------------------------------------------------------
-- Somebody, or real infrastructure through the API, saying a copy was taken.
--
-- NOTHING IN THIS REPOSITORY WRITES TO THIS TABLE BY ITSELF. That is the fact
-- the surface over it has to keep saying: an empty table means no backup has
-- been recorded, which is not the same as no backup having been taken, and
-- neither of those is a recovery point objective.
CREATE TABLE IF NOT EXISTS backup_records (
    id              BIGSERIAL PRIMARY KEY,
    backup_uid      UUID NOT NULL DEFAULT gen_random_uuid(),

    -- What was copied. 'database' and 'storage' are the two things this
    -- deployment has; 'other' is for anything a real backup system reports
    -- that these do not cover.
    target          TEXT NOT NULL
                    CONSTRAINT backup_target
                    CHECK (target IN ('database', 'storage', 'other')),
    status          TEXT NOT NULL
                    CONSTRAINT backup_status
                    CHECK (status IN ('succeeded', 'failed', 'partial')),

    started_at      TIMESTAMPTZ NOT NULL,
    finished_at     TIMESTAMPTZ,
    size_bytes      BIGINT CONSTRAINT backup_size CHECK (size_bytes IS NULL OR size_bytes >= 0),
    -- Where it is, in words. Deliberately not a path or a credential: this
    -- table says a copy exists and roughly where to ask for it, and nothing
    -- here should ever be enough to fetch one.
    location_note   TEXT,

    -- Whether a person typed this in or a backup system reported it. A figure
    -- entered by hand and a figure reported by infrastructure are worth
    -- different amounts, and a reader should not have to guess which.
    source          TEXT NOT NULL DEFAULT 'manual'
                    CONSTRAINT backup_source CHECK (source IN ('manual', 'api')),
    recorded_by     BIGINT REFERENCES app_users(id) ON DELETE SET NULL,
    notes           TEXT,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),

    CONSTRAINT backup_finished_after_start
        CHECK (finished_at IS NULL OR finished_at >= started_at),
    -- A succeeded backup finished. One that did not finish did not succeed.
    CONSTRAINT backup_succeeded_is_finished
        CHECK (status <> 'succeeded' OR finished_at IS NOT NULL)
);
CREATE UNIQUE INDEX IF NOT EXISTS backup_records_uid_idx ON backup_records (backup_uid);
CREATE INDEX IF NOT EXISTS backup_records_recent_idx ON backup_records (target, started_at DESC);
CREATE INDEX IF NOT EXISTS backup_records_good_idx
    ON backup_records (target, finished_at DESC) WHERE status = 'succeeded';

-- ---------------------------------------------------------------------------
-- Restore tests
-- ---------------------------------------------------------------------------
-- A backup nobody has restored is a hypothesis. This records the experiment.
--
-- `backup_uid` is a plain column rather than a foreign key: a restore test may
-- be of a copy taken before this table existed, or of one a backup system
-- holds and never reported here, and refusing to record the test because the
-- backup is not in our register would be the wrong way round.
CREATE TABLE IF NOT EXISTS restore_tests (
    id              BIGSERIAL PRIMARY KEY,
    test_uid        UUID NOT NULL DEFAULT gen_random_uuid(),
    backup_uid      UUID,

    performed_at    TIMESTAMPTZ NOT NULL,
    outcome         TEXT NOT NULL
                    CONSTRAINT restore_outcome
                    CHECK (outcome IN ('succeeded', 'failed', 'partial')),
    -- How long it took, which is the only honest basis for a recovery time
    -- objective: a target with no restore behind it is a hope.
    duration_minutes INTEGER
                    CONSTRAINT restore_duration
                    CHECK (duration_minutes IS NULL OR duration_minutes >= 0),
    -- What was lost, in words. Not a number: "the last eleven minutes of
    -- writes" is a finding, and a column of minutes invites somebody to
    -- average them.
    data_loss_note  TEXT,
    restored_to     TEXT,

    performed_by    BIGINT REFERENCES app_users(id) ON DELETE SET NULL,
    notes           TEXT,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),

    CONSTRAINT restore_findings_said
        CHECK (outcome = 'succeeded' OR length(btrim(COALESCE(notes, ''))) >= 10)
);
CREATE UNIQUE INDEX IF NOT EXISTS restore_tests_uid_idx ON restore_tests (test_uid);
CREATE INDEX IF NOT EXISTS restore_tests_recent_idx ON restore_tests (performed_at DESC);
