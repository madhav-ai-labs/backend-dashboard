-- Compliance records: tracked deletion, and notice acceptance.
--
-- WHY A DELETION IS A ROW
--
-- "Deleted" used to mean one of three different things depending on the path:
-- a matter row removed with its documents left behind, a payload purged with
-- earlier versions still in metadata, or a flag. None of them could answer the
-- question a deletion has to answer: what was removed, from where, and is it
-- finished?
--
-- A deletion request is that answer. It walks a fixed sequence of stores, and
-- each stop is recorded with what was found there, so a deletion that stopped
-- half way says so instead of looking complete. A legal hold is a state of its
-- own (`legal_hold`), never a silent failure.
--
--   requested → authorized → queued → primary_data_removed → derived_data_removed
--     → search_removed → vector_removed → cache_invalidated → pending_jobs_cancelled
--     → external_processors_handled → completed
--   (or: legal_hold, cancelled, failed)
--
-- `queued` is the grace period: the item is marked for deletion, hidden from
-- lists and restorable. Nothing is removed before `purge_after`.
--
-- Idempotent: safe to run repeatedly. Nothing here moves or deletes data.

CREATE TABLE IF NOT EXISTS deletion_requests (
    id               BIGSERIAL PRIMARY KEY,
    request_uid      UUID NOT NULL DEFAULT gen_random_uuid() UNIQUE,
    organization_id  BIGINT NOT NULL,
    resource_type    TEXT NOT NULL,
    resource_id      BIGINT NOT NULL,
    resource_uid     TEXT NOT NULL,
    -- A matter's deletion carries its documents, drafts, sessions and events
    -- as children, so one restore undoes exactly what one delete scheduled.
    parent_id        BIGINT REFERENCES deletion_requests(id) ON DELETE CASCADE,
    state            TEXT NOT NULL DEFAULT 'requested',
    reason           TEXT NOT NULL DEFAULT '',
    requested_by     BIGINT,
    purge_after      TIMESTAMPTZ,
    error            TEXT,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    completed_at     TIMESTAMPTZ,
    CONSTRAINT deletion_requests_state_check CHECK (state IN (
        'requested', 'authorized', 'queued', 'primary_data_removed', 'derived_data_removed',
        'search_removed', 'vector_removed', 'cache_invalidated', 'pending_jobs_cancelled',
        'external_processors_handled', 'completed', 'legal_hold', 'cancelled', 'failed'))
);

-- One open request per item: a second Delete finds the first.
CREATE UNIQUE INDEX IF NOT EXISTS deletion_requests_open_idx
    ON deletion_requests (resource_type, resource_id)
    WHERE state NOT IN ('completed', 'cancelled');
CREATE INDEX IF NOT EXISTS deletion_requests_org_idx ON deletion_requests (organization_id, state);
CREATE INDEX IF NOT EXISTS deletion_requests_parent_idx ON deletion_requests (parent_id);
CREATE INDEX IF NOT EXISTS deletion_requests_due_idx ON deletion_requests (purge_after)
    WHERE state = 'queued';

-- What each stop found and did. Counts and flags only: a record of a deletion
-- must not become a copy of what was deleted.
CREATE TABLE IF NOT EXISTS deletion_request_steps (
    id           BIGSERIAL PRIMARY KEY,
    request_id   BIGINT NOT NULL REFERENCES deletion_requests(id) ON DELETE CASCADE,
    step         TEXT NOT NULL,
    status       TEXT NOT NULL DEFAULT 'succeeded',
    detail       JSONB NOT NULL DEFAULT '{}'::jsonb,
    finished_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT deletion_request_steps_status_check CHECK (status IN ('succeeded', 'skipped', 'failed')),
    CONSTRAINT deletion_request_steps_unique UNIQUE (request_id, step)
);

-- ---------------------------------------------------------------------------
-- Notice acceptance
--
-- A notice shown in the browser is not evidence that anyone saw it. This
-- records which version of which document a person accepted, and when. It
-- stores no content the user wrote and no copy of the document: the version
-- identifies the text, which lives in Backend/compliance/policies/.
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS policy_acceptances (
    id           BIGSERIAL PRIMARY KEY,
    user_id      BIGINT NOT NULL REFERENCES app_users(id) ON DELETE CASCADE,
    policy_key   TEXT NOT NULL,
    version      TEXT NOT NULL,
    accepted_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    request_ref  TEXT,
    CONSTRAINT policy_acceptances_unique UNIQUE (user_id, policy_key, version)
);
CREATE INDEX IF NOT EXISTS policy_acceptances_user_idx ON policy_acceptances (user_id, policy_key);
