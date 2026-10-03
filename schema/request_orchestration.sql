-- Madhav.ai Request & Workflow Orchestration — v3.
--
-- Postgres is the system of record (§1). Every expensive operation becomes a
-- request -> workflow -> jobs -> tasks, created in ONE transaction together with
-- its outbox rows and audit event, so a job can never exist without being
-- delivered or recorded.
--
-- Control plane (§6): the orch_* tables, quota_limits, rate_buckets, fair_share,
-- dependency_health, operation_stats. Trust: ai_provenance, audit_events.
-- No data-plane table is altered.
--
-- Idempotent: safe to run repeatedly.

-- ---------------------------------------------------------------------------
-- Requests — what a user asked for, and the idempotency record (§16)
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS orch_requests (
    id                     BIGSERIAL PRIMARY KEY,
    request_uid            UUID NOT NULL DEFAULT gen_random_uuid() UNIQUE,
    organization_id        BIGINT NOT NULL,
    user_id                BIGINT,
    matter_id              BIGINT,
    case_uid               TEXT,
    operation              TEXT NOT NULL,
    execution_mode         TEXT NOT NULL,
    idempotency_key        TEXT,
    -- (tenant, operation): the same key means different things to different
    -- operations and different organisations.
    idempotency_scope      TEXT,
    request_fingerprint    TEXT NOT NULL,
    status                 TEXT NOT NULL DEFAULT 'accepted'
        CHECK (status IN ('accepted', 'completed', 'failed', 'cancelled')),
    workflow_id            BIGINT,
    -- The cached outcome a completed replay returns.
    response               JSONB,
    created_at             TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at             TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    expires_at             TIMESTAMPTZ NOT NULL DEFAULT NOW() + INTERVAL '24 hours'
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_orch_requests_idempotency
    ON orch_requests (idempotency_scope, idempotency_key) WHERE idempotency_key IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_orch_requests_tenant ON orch_requests (organization_id, created_at DESC);

-- ---------------------------------------------------------------------------
-- Workflows — the durable state machine for a request (§3)
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS orch_workflows (
    id                BIGSERIAL PRIMARY KEY,
    workflow_uid      UUID NOT NULL DEFAULT gen_random_uuid() UNIQUE,
    request_id        BIGINT REFERENCES orch_requests(id) ON DELETE CASCADE,
    organization_id   BIGINT NOT NULL,
    user_id           BIGINT,
    operation         TEXT NOT NULL,
    status            TEXT NOT NULL DEFAULT 'created'
        CHECK (status IN ('created', 'running', 'succeeded', 'partially_failed', 'failed', 'cancelled')),
    current_step      TEXT,
    progress          JSONB NOT NULL DEFAULT '{}'::jsonb,
    result            JSONB,
    error_code        TEXT,
    error_detail      TEXT,
    created_at        TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    started_at        TIMESTAMPTZ,
    finished_at       TIMESTAMPTZ,
    updated_at        TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_orch_workflows_status ON orch_workflows (status, updated_at);

ALTER TABLE orch_requests DROP CONSTRAINT IF EXISTS orch_requests_workflow_fk;
ALTER TABLE orch_requests ADD CONSTRAINT orch_requests_workflow_fk
    FOREIGN KEY (workflow_id) REFERENCES orch_workflows(id) ON DELETE SET NULL;

-- ---------------------------------------------------------------------------
-- Jobs — the schedulable unit (§5)
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS orch_jobs (
    id                  BIGSERIAL PRIMARY KEY,
    job_uid             UUID NOT NULL DEFAULT gen_random_uuid() UNIQUE,
    workflow_id         BIGINT NOT NULL REFERENCES orch_workflows(id) ON DELETE CASCADE,
    request_id          BIGINT REFERENCES orch_requests(id) ON DELETE CASCADE,
    organization_id     BIGINT NOT NULL,
    user_id             BIGINT,
    matter_id           BIGINT,
    case_uid            TEXT,
    operation           TEXT NOT NULL,
    -- The node name inside its workflow, and the nodes it waits for.
    step_key            TEXT NOT NULL DEFAULT 'main',
    depends_on          TEXT[] NOT NULL DEFAULT '{}',
    tenant              JSONB NOT NULL,

    queue_class         TEXT NOT NULL CHECK (queue_class IN ('fast', 'ai', 'heavy')),
    execution_mode      TEXT NOT NULL CHECK (execution_mode IN ('interactive', 'attached', 'detached')),
    priority_class      TEXT NOT NULL,
    gate_priority       SMALLINT NOT NULL,
    gate_rank           SMALLINT NOT NULL DEFAULT 0,
    slo_class           TEXT NOT NULL,
    resource_profile    JSONB NOT NULL DEFAULT '{}'::jsonb,
    -- §24: exactly the state of the world the job was admitted against.
    version_snapshot    JSONB NOT NULL DEFAULT '{}'::jsonb,
    payload             JSONB NOT NULL DEFAULT '{}'::jsonb,

    status              TEXT NOT NULL DEFAULT 'created' CHECK (status IN (
        'created', 'queued', 'running', 'committing', 'retrying', 'succeeded', 'degraded',
        'validation_failed', 'failed', 'cancelled', 'expired', 'dead_letter')),
    attempts            INTEGER NOT NULL DEFAULT 0,
    max_attempts        INTEGER NOT NULL DEFAULT 3,
    next_attempt_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    locked_by           TEXT,
    locked_until        TIMESTAMPTZ,
    deadline_at         TIMESTAMPTZ,
    expires_at          TIMESTAMPTZ,
    cancel_requested    BOOLEAN NOT NULL DEFAULT FALSE,
    cancel_reason       TEXT,
    -- A running job's text so far, coalesced (<= 1 write/s) so a reattaching
    -- view can show what has been typed without storing every token.
    partial_output      TEXT,

    result              JSONB,
    error_code          TEXT,
    error_detail        TEXT,
    validation_status   TEXT,
    degradation         JSONB,
    stale_decision      JSONB,

    model_name          TEXT,
    tokens_input        INTEGER NOT NULL DEFAULT 0,
    tokens_output       INTEGER NOT NULL DEFAULT 0,
    cost_estimate       NUMERIC(14, 6) NOT NULL DEFAULT 0,
    cost_actual         NUMERIC(14, 6) NOT NULL DEFAULT 0,
    llm_latency_ms      INTEGER NOT NULL DEFAULT 0,

    -- Operation-level exactly-once key, e.g. heal:{case}:{source}:{metadata}.
    -- Unique among ACTIVE jobs only (index below): an operation with "forever"
    -- dedupe also treats a finished job as the answer, which the Request Manager
    -- enforces by lookup; a research preset may be generated again later.
    dedupe_key          TEXT,
    worker_id           TEXT,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    queued_at           TIMESTAMPTZ,
    started_at          TIMESTAMPTZ,
    finished_at         TIMESTAMPTZ,
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (workflow_id, step_key)
);
CREATE INDEX IF NOT EXISTS idx_orch_jobs_status ON orch_jobs (status, queue_class);
CREATE INDEX IF NOT EXISTS idx_orch_jobs_tenant_active ON orch_jobs (organization_id, user_id, status)
    WHERE status IN ('created', 'queued', 'running', 'committing', 'retrying');
CREATE INDEX IF NOT EXISTS idx_orch_jobs_case_active ON orch_jobs (case_uid, status)
    WHERE status IN ('created', 'queued', 'running', 'committing', 'retrying');
-- Before the Research loader the key was unique across all jobs, forever.
ALTER TABLE orch_jobs DROP CONSTRAINT IF EXISTS orch_jobs_dedupe_key_key;
CREATE UNIQUE INDEX IF NOT EXISTS uq_orch_jobs_dedupe_active ON orch_jobs (dedupe_key)
    WHERE dedupe_key IS NOT NULL AND status IN ('created', 'queued', 'running', 'committing', 'retrying');
CREATE INDEX IF NOT EXISTS idx_orch_jobs_dedupe ON orch_jobs (dedupe_key, id DESC) WHERE dedupe_key IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_orch_jobs_lease ON orch_jobs (locked_until) WHERE status IN ('running', 'committing');
CREATE INDEX IF NOT EXISTS idx_orch_jobs_operation ON orch_jobs (operation, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_orch_jobs_org_day ON orch_jobs (organization_id, created_at);

-- Individual execution steps inside a job's worker (§3 "Task").
CREATE TABLE IF NOT EXISTS orch_tasks (
    id            BIGSERIAL PRIMARY KEY,
    job_id        BIGINT NOT NULL REFERENCES orch_jobs(id) ON DELETE CASCADE,
    name          TEXT NOT NULL,
    status        TEXT NOT NULL DEFAULT 'running' CHECK (status IN ('running', 'succeeded', 'failed', 'skipped')),
    detail        JSONB NOT NULL DEFAULT '{}'::jsonb,
    started_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    finished_at   TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS idx_orch_tasks_job ON orch_tasks (job_id, id);

-- Durable progress milestones. Tokens are live-only; `partial_output` above
-- carries the text so far.
CREATE TABLE IF NOT EXISTS orch_job_events (
    id            BIGSERIAL PRIMARY KEY,
    job_id        BIGINT NOT NULL REFERENCES orch_jobs(id) ON DELETE CASCADE,
    workflow_id   BIGINT NOT NULL REFERENCES orch_workflows(id) ON DELETE CASCADE,
    seq           INTEGER NOT NULL,
    event         TEXT NOT NULL,
    data          JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (job_id, seq)
);
CREATE INDEX IF NOT EXISTS idx_orch_job_events_workflow ON orch_job_events (workflow_id, id);

-- ---------------------------------------------------------------------------
-- The transactional outbox (§7) and the Postgres queue backend
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS orch_outbox (
    id             BIGSERIAL PRIMARY KEY,
    job_id         BIGINT NOT NULL REFERENCES orch_jobs(id) ON DELETE CASCADE,
    queue_class    TEXT NOT NULL,
    available_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    created_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    delivered_at   TIMESTAMPTZ,
    attempts       INTEGER NOT NULL DEFAULT 0,
    last_error     TEXT
);
CREATE INDEX IF NOT EXISTS idx_orch_outbox_undelivered ON orch_outbox (available_at, id) WHERE delivered_at IS NULL;

-- What the Postgres backend holds. The Redis backend would hold the same thing
-- in lists; either way it is disposable — recovery rebuilds it from orch_jobs
-- and the outbox (§36).
CREATE TABLE IF NOT EXISTS orch_queue_items (
    job_id          BIGINT PRIMARY KEY REFERENCES orch_jobs(id) ON DELETE CASCADE,
    queue_class     TEXT NOT NULL,
    organization_id BIGINT NOT NULL,
    gate_priority   SMALLINT NOT NULL,
    gate_rank       SMALLINT NOT NULL DEFAULT 0,
    fair_tag        DOUBLE PRECISION NOT NULL DEFAULT 0,
    user_tag        DOUBLE PRECISION NOT NULL DEFAULT 0,
    reserved_org    BIGINT,
    available_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    enqueued_at     TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
ALTER TABLE orch_queue_items ADD COLUMN IF NOT EXISTS user_tag DOUBLE PRECISION NOT NULL DEFAULT 0;
DROP INDEX IF EXISTS idx_orch_queue_items_claim;
CREATE INDEX IF NOT EXISTS idx_orch_queue_items_claim_v2
    ON orch_queue_items (queue_class, gate_priority, gate_rank, fair_tag, user_tag, job_id);

-- ---------------------------------------------------------------------------
-- Quotas, rate buckets, fairness (§10, §20)
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS quota_limits (
    id           BIGSERIAL PRIMARY KEY,
    plan_type    TEXT NOT NULL,
    scope        TEXT NOT NULL CHECK (scope IN ('global', 'organization', 'user', 'case')),
    metric       TEXT NOT NULL,
    queue_class  TEXT NOT NULL DEFAULT '*',
    limit_value  NUMERIC NOT NULL,
    updated_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (plan_type, scope, metric, queue_class)
);

-- Generous beta defaults: set so one lawyer, or a whole small firm, never meets
-- them in normal use. Tighten per plan as beta widens.
INSERT INTO quota_limits (plan_type, scope, metric, queue_class, limit_value) VALUES
    ('default', 'global',       'concurrent_jobs',       '*',     500),
    ('default', 'organization', 'concurrent_jobs',       '*',     200),
    ('default', 'organization', 'concurrent_jobs',       'ai',    60),
    ('default', 'organization', 'concurrent_jobs',       'heavy', 20),
    ('default', 'organization', 'requests_per_minute',   '*',     1200),
    ('default', 'organization', 'tokens_per_day',        '*',     20000000),
    ('default', 'user',         'concurrent_jobs',       '*',     60),
    ('default', 'user',         'concurrent_jobs',       'ai',    20),
    ('default', 'user',         'concurrent_jobs',       'heavy', 6),
    ('default', 'user',         'requests_per_minute',   '*',     300),
    ('default', 'user',         'tokens_per_day',        '*',     5000000),
    ('default', 'case',         'concurrent_jobs',       '*',     30),
    ('default', 'organization', 'model_tokens_per_minute', 'ai',  2000000),
    -- Opening a judgment queues up to nine background generations as the
    -- platform. The limit belongs to the person doing the opening, so one
    -- account cannot use shared prefetch as an unmetered amplifier.
    ('default', 'user',         'prefetch_opens_per_minute', '*', 20)
ON CONFLICT (plan_type, scope, metric, queue_class) DO NOTHING;

CREATE TABLE IF NOT EXISTS rate_buckets (
    bucket_key       TEXT PRIMARY KEY,
    tokens           DOUBLE PRECISION NOT NULL,
    capacity         DOUBLE PRECISION NOT NULL,
    refill_per_s     DOUBLE PRECISION NOT NULL,
    updated_at       TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- One virtual-time fair-share state, shared by the queue claim order and the
-- model gate (§10). Persisted so a restart does not reset who has had a turn.
CREATE TABLE IF NOT EXISTS fair_share (
    tenant_key       TEXT PRIMARY KEY,
    weight           DOUBLE PRECISION NOT NULL DEFAULT 1,
    last_finish_tag  DOUBLE PRECISION NOT NULL DEFAULT 0,
    updated_at       TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- Rolling actuals per operation: the estimates admission control reasons with.
CREATE TABLE IF NOT EXISTS operation_stats (
    operation        TEXT PRIMARY KEY,
    samples          INTEGER NOT NULL DEFAULT 0,
    avg_wait_ms      DOUBLE PRECISION NOT NULL DEFAULT 0,
    avg_exec_ms      DOUBLE PRECISION NOT NULL DEFAULT 0,
    max_exec_ms      DOUBLE PRECISION NOT NULL DEFAULT 0,
    avg_tokens       DOUBLE PRECISION NOT NULL DEFAULT 0,
    updated_at       TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- ---------------------------------------------------------------------------
-- Dependency health (§22)
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS dependency_health (
    dependency       TEXT PRIMARY KEY,
    state            TEXT NOT NULL CHECK (state IN ('available', 'degraded', 'unavailable')),
    breaker_state    TEXT NOT NULL DEFAULT 'closed' CHECK (breaker_state IN ('closed', 'open', 'half_open')),
    detail           TEXT,
    checked_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    changed_at       TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE TABLE IF NOT EXISTS dependency_health_events (
    id            BIGSERIAL PRIMARY KEY,
    dependency    TEXT NOT NULL,
    from_state    TEXT,
    to_state      TEXT NOT NULL,
    detail        TEXT,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_dependency_health_events ON dependency_health_events (dependency, id DESC);

-- ---------------------------------------------------------------------------
-- AI provenance (§27)
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS ai_provenance (
    id                   BIGSERIAL PRIMARY KEY,
    provenance_uid       UUID NOT NULL DEFAULT gen_random_uuid() UNIQUE,
    job_id               BIGINT REFERENCES orch_jobs(id) ON DELETE SET NULL,
    organization_id      BIGINT NOT NULL,
    operation            TEXT NOT NULL,
    result_type          TEXT NOT NULL,
    result_id            TEXT,
    model                TEXT,
    model_version        TEXT,
    prompt_version       TEXT,
    pipeline_version     TEXT,
    version_snapshot     JSONB NOT NULL DEFAULT '{}'::jsonb,
    source_documents     TEXT[] NOT NULL DEFAULT '{}',
    source_chunks        TEXT[] NOT NULL DEFAULT '{}',
    source_paragraphs    TEXT[] NOT NULL DEFAULT '{}',
    retrieval_method     TEXT,
    citations            JSONB NOT NULL DEFAULT '[]'::jsonb,
    validation_status    TEXT,
    degradation_level    SMALLINT,
    generated_at         TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_ai_provenance_result ON ai_provenance (result_type, result_id);
CREATE INDEX IF NOT EXISTS idx_ai_provenance_job ON ai_provenance (job_id);

-- ---------------------------------------------------------------------------
-- The immutable audit stream (§33)
--
-- Append-only by trigger AND tamper-evident: each row carries the sha256 of the
-- previous row for its tenant, so an edited or deleted row breaks the chain
-- even for someone able to disable the trigger. `audit_logs` (schema-v4) keeps
-- receiving what it always did.
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS audit_events (
    id               BIGSERIAL PRIMARY KEY,
    event_uid        UUID NOT NULL DEFAULT gen_random_uuid() UNIQUE,
    organization_id  BIGINT,
    actor_id         BIGINT,
    event_type       TEXT NOT NULL,
    resource_type    TEXT,
    resource_id      TEXT,
    request_id       BIGINT,
    job_id           BIGINT,
    metadata         JSONB NOT NULL DEFAULT '{}'::jsonb,
    prev_hash        TEXT,
    hash             TEXT NOT NULL,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_audit_events_tenant ON audit_events (organization_id, id);
CREATE INDEX IF NOT EXISTS idx_audit_events_type ON audit_events (event_type, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_audit_events_resource ON audit_events (resource_type, resource_id);

CREATE OR REPLACE FUNCTION fn_audit_events_immutable()
RETURNS trigger
LANGUAGE plpgsql
AS $fn$
BEGIN
    -- The same explicit, transaction-scoped hatch as metadata_application_log:
    -- for suites removing their own fixtures and deliberate operator purges only.
    IF current_setting('madhav.audit_maintenance', true) = 'on' THEN
        IF TG_OP = 'DELETE' THEN
            RETURN OLD;
        END IF;
        RETURN NEW;
    END IF;
    RAISE EXCEPTION 'audit_events is append-only: % is not permitted', TG_OP
        USING ERRCODE = 'insufficient_privilege';
END;
$fn$;

DROP TRIGGER IF EXISTS trg_audit_events_immutable ON audit_events;
CREATE TRIGGER trg_audit_events_immutable
    BEFORE UPDATE OR DELETE ON audit_events
    FOR EACH ROW EXECUTE FUNCTION fn_audit_events_immutable();

-- ---------------------------------------------------------------------------
-- Drill writes (§36)
--
-- The one domain write the `system.*` diagnostic operations make, so the
-- recovery drill and the check suites can prove "a cancelled job commits
-- nothing" and "a replayed job commits once" against a real table instead of
-- a mock. Owned by those operations alone; nothing else reads it.
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS orch_drill_writes (
    id               BIGSERIAL PRIMARY KEY,
    organization_id  BIGINT NOT NULL,
    job_uid          UUID NOT NULL,
    note             TEXT,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_orch_drill_writes_job ON orch_drill_writes (job_uid);
