-- Research Mode Phase 2 — the Research Archive, source versions, and the durable
-- model-job queue that self-healing runs on.
--
-- Three tables and one trigger. Everything else Phase 2 needs already exists in
-- the schema-v4 project and is reused rather than duplicated:
--
--   metadata_correction_candidates   the proposal store (0 rows before this)
--   metadata_application_log         the audit log
--   v_resolved_cases                 overlays APPROVED corrections onto
--                                    legal_cases without modifying it — which
--                                    is how "never alter the original" holds:
--                                    nothing in Phase 2 ever UPDATEs legal_cases.
--
-- Idempotent: safe to run repeatedly.

-- ---------------------------------------------------------------------------
-- case_source_versions
--
-- What an analysis or a healing check was derived FROM. Immutable: a row is only
-- ever inserted, and only when one of the two hashes differs from every version
-- already recorded for the case. `version_no` is what a person reads ("source
-- v3"); the hashes are what a machine compares.
--
--   source_content_hash  the judgment text the analysis rests on (chunks, or
--                        paragraphs for cases that were never chunked)
--   metadata_hash        the RAW healable metadata fields. Raw, deliberately:
--                        an approved correction changes the resolved view, not
--                        the raw row, so approving one cannot make the case
--                        eligible for healing again and loop.
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS case_source_versions (
    id                   BIGSERIAL PRIMARY KEY,
    case_uid             TEXT NOT NULL,
    version_no           INTEGER NOT NULL,
    source_content_hash  TEXT NOT NULL,
    metadata_hash        TEXT NOT NULL,
    created_at           TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (case_uid, source_content_hash, metadata_hash),
    UNIQUE (case_uid, version_no)
);

CREATE INDEX IF NOT EXISTS idx_case_source_versions_latest
    ON case_source_versions (case_uid, version_no DESC);


-- ---------------------------------------------------------------------------
-- research_analyses
--
-- The Research Archive: one row per generated analysis of one preset of one
-- judgment. Shared across users — it belongs to the judgment, not to whoever
-- caused it to be generated.
--
-- Never overwritten. A refresh inserts a new row; only once it has generated
-- and passed the guard does the previous `current` become `historical`. So the
-- full chain "which source -> which preset version -> which model -> which
-- analysis" survives every regeneration.
--
-- Staleness is NOT a status here. It is derived on read by comparing
-- `source_content_hash` with the case's current source, and by looking for
-- identity corrections approved after `generated_at` — so it is always right
-- and nothing has to fan out writes when a source or a correction changes.
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS research_analyses (
    id                      BIGSERIAL PRIMARY KEY,
    analysis_uid            UUID NOT NULL DEFAULT gen_random_uuid() UNIQUE,
    case_id                 BIGINT REFERENCES legal_cases(id) ON DELETE CASCADE,
    case_uid                TEXT NOT NULL,
    -- The preset id, exactly as research/presets.py spells it — the same key the
    -- frontend's tab ids use.
    preset                  TEXT NOT NULL,
    analysis_version        INTEGER NOT NULL,
    status                  TEXT NOT NULL
        CHECK (status IN ('generating', 'current', 'historical', 'failed')),

    source_version_id       BIGINT REFERENCES case_source_versions(id) ON DELETE SET NULL,
    source_content_hash     TEXT NOT NULL,
    -- Hash of the preset's objective, guardrails and prompt template.
    preset_version          TEXT NOT NULL,
    model_version           TEXT,

    answer                  TEXT,
    evidence                JSONB NOT NULL DEFAULT '[]'::jsonb,
    verification            JSONB,
    evidence_paragraph_ids  TEXT[] NOT NULL DEFAULT '{}',
    evidence_chunk_ids      TEXT[] NOT NULL DEFAULT '{}',
    error                   TEXT,

    -- Who caused it. Provenance only: the archive is shared, never per-user.
    requested_by_user_id    BIGINT,
    priority                SMALLINT,

    created_at              TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    generated_at            TIMESTAMPTZ,
    superseded_by           BIGINT REFERENCES research_analyses(id) ON DELETE SET NULL,

    UNIQUE (case_uid, preset, analysis_version)
);

-- At most one current analysis per preset of a judgment, and at most one being
-- generated. The second index is the claim that stops two users opening the same
-- unarchived tab from paying for the same generation twice.
CREATE UNIQUE INDEX IF NOT EXISTS uq_research_analyses_current
    ON research_analyses (case_uid, preset) WHERE status = 'current';
CREATE UNIQUE INDEX IF NOT EXISTS uq_research_analyses_generating
    ON research_analyses (case_uid, preset) WHERE status = 'generating';
CREATE INDEX IF NOT EXISTS idx_research_analyses_case
    ON research_analyses (case_uid, preset, analysis_version DESC);


-- ---------------------------------------------------------------------------
-- model_jobs
--
-- The durable, priority-ordered queue for model work that no one is waiting on.
-- Postgres rather than Redis (which this deployment does not run) and rather
-- than the in-memory `jobs/` store (which is lost on restart).
--
-- Claimed with SELECT ... FOR UPDATE SKIP LOCKED, so it is safe with more than
-- one worker later. `locked_until` is a lease: a worker that dies mid-job stops
-- renewing it and the job becomes claimable again.
--
-- `dedupe_key` is unique across ALL statuses. For healing it is
-- heal:{case_uid}:{source_content_hash}:{metadata_hash}, so a completed row is
-- the cached result for that version of the case and the same version is never
-- processed twice. A manual requeue resets that row instead of adding another.
--
-- Priorities: 0 user research/drafting · 1 user-triggered background work ·
-- 2 on-demand healing · 3 bulk corpus repair. Only 1-3 are ever queued here;
-- P0 work runs in the request that needs it.
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS model_jobs (
    id                 BIGSERIAL PRIMARY KEY,
    job_uid            UUID NOT NULL DEFAULT gen_random_uuid() UNIQUE,
    job_type           TEXT NOT NULL,
    priority           SMALLINT NOT NULL CHECK (priority BETWEEN 0 AND 3),
    dedupe_key         TEXT NOT NULL UNIQUE,
    case_uid           TEXT,
    source_version_id  BIGINT REFERENCES case_source_versions(id) ON DELETE SET NULL,
    payload            JSONB NOT NULL DEFAULT '{}'::jsonb,

    status             TEXT NOT NULL DEFAULT 'queued'
        CHECK (status IN ('queued', 'running', 'completed', 'retryable',
                          'permanently_failed', 'skipped')),
    attempts           INTEGER NOT NULL DEFAULT 0,
    max_attempts       INTEGER NOT NULL DEFAULT 3,
    next_attempt_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    locked_by          TEXT,
    locked_until       TIMESTAMPTZ,
    -- Times a job gave up its slot to user work. Not an attempt: yielding is
    -- the scheduler working, not the job failing.
    yields             INTEGER NOT NULL DEFAULT 0,
    last_error         TEXT,
    result             JSONB,

    created_at         TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at         TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    started_at         TIMESTAMPTZ,
    finished_at        TIMESTAMPTZ
);

-- The claim query's access path: claimable rows, best priority first.
CREATE INDEX IF NOT EXISTS idx_model_jobs_claimable
    ON model_jobs (priority, next_attempt_at, id)
    WHERE status IN ('queued', 'retryable');
CREATE INDEX IF NOT EXISTS idx_model_jobs_status ON model_jobs (job_type, status);
CREATE INDEX IF NOT EXISTS idx_model_jobs_case ON model_jobs (case_uid);
CREATE INDEX IF NOT EXISTS idx_model_jobs_lease
    ON model_jobs (locked_until) WHERE status = 'running';


-- ---------------------------------------------------------------------------
-- metadata_application_log is append-only.
--
-- Every approval, auto-application and revert of a metadata correction writes
-- one row here, and the review brief requires that record to be immutable.
-- Enforced in the database, not just by the absence of an update endpoint: a
-- future script with a stray UPDATE would otherwise rewrite history silently.
--
-- The only DDL this file applies to a table the schema-v4 project owns. It adds
-- no column; DROP TRIGGER reverses it.
--
-- ⚠️ Consequences worth knowing:
--   * `correction_id ... ON DELETE SET NULL` is itself an UPDATE of this table,
--     so a correction candidate that has audit rows cannot be deleted. That is
--     the point: a correction with a history is not something to erase.
--   * The one way through is an explicit, transaction-scoped maintenance flag:
--         SET LOCAL madhav.audit_maintenance = 'on';
--     It exists for the check suites to remove their own fixtures, and for a
--     deliberate operator purge. It cannot leak past the transaction that set it.
-- ---------------------------------------------------------------------------
CREATE OR REPLACE FUNCTION fn_metadata_application_log_immutable()
RETURNS trigger
LANGUAGE plpgsql
AS $fn$
BEGIN
    IF current_setting('madhav.audit_maintenance', true) = 'on' THEN
        IF TG_OP = 'DELETE' THEN
            RETURN OLD;
        END IF;
        RETURN NEW;
    END IF;
    RAISE EXCEPTION 'metadata_application_log is append-only: % is not permitted', TG_OP
        USING ERRCODE = 'insufficient_privilege';
END;
$fn$;

DROP TRIGGER IF EXISTS trg_metadata_application_log_immutable ON metadata_application_log;
CREATE TRIGGER trg_metadata_application_log_immutable
    BEFORE UPDATE OR DELETE ON metadata_application_log
    FOR EACH ROW EXECUTE FUNCTION fn_metadata_application_log_immutable();
