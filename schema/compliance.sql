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

-- ---------------------------------------------------------------------------
-- Account deletion
--
-- Closing an account used to set one flag. The person's own workspace, their
-- profile, their sign-in details and every record that named them stayed, and
-- the screen said "deleted". This is the request that actually removes them:
-- scheduled with a grace period, restorable until it runs, and then walked
-- store by store with a record of each stop (account/deletion.py).
--
-- `requests` lists the deletion requests this one created for the contents of
-- the Personal workspace, so restoring the account restores exactly those and
-- nothing the person had deleted separately beforehand.
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS account_deletions (
    id               BIGSERIAL PRIMARY KEY,
    deletion_uid     UUID NOT NULL DEFAULT gen_random_uuid() UNIQUE,
    user_id          BIGINT NOT NULL REFERENCES app_users(id) ON DELETE CASCADE,
    organization_id  BIGINT,
    state            TEXT NOT NULL DEFAULT 'scheduled',
    reason           TEXT NOT NULL DEFAULT '',
    purge_after      TIMESTAMPTZ NOT NULL,
    requests         JSONB NOT NULL DEFAULT '[]'::jsonb,
    -- Why a deletion that is due has not finished (a legal hold placed since).
    waiting_on       TEXT,
    error            TEXT,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    completed_at     TIMESTAMPTZ,
    CONSTRAINT account_deletions_state_check CHECK (state IN ('scheduled', 'cancelled', 'completed', 'failed'))
);

-- One open deletion per account: a second request finds the first.
CREATE UNIQUE INDEX IF NOT EXISTS account_deletions_open_idx
    ON account_deletions (user_id) WHERE state IN ('scheduled', 'failed');
CREATE INDEX IF NOT EXISTS account_deletions_due_idx
    ON account_deletions (purge_after) WHERE state IN ('scheduled', 'failed');

-- One row per store visited. `detail` holds counts, never content.
CREATE TABLE IF NOT EXISTS account_deletion_steps (
    id           BIGSERIAL PRIMARY KEY,
    deletion_id  BIGINT NOT NULL REFERENCES account_deletions(id) ON DELETE CASCADE,
    step         TEXT NOT NULL,
    status       TEXT NOT NULL DEFAULT 'succeeded',
    detail       JSONB NOT NULL DEFAULT '{}'::jsonb,
    finished_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT account_deletion_steps_status_check CHECK (status IN ('succeeded', 'skipped', 'failed')),
    CONSTRAINT account_deletion_steps_unique UNIQUE (deletion_id, step)
);

-- ---------------------------------------------------------------------------
-- Email verification
--
-- Registering proved nothing about who held the address typed into the form.
-- A code is now sent to it, and the account can do nothing but confirm it
-- until the code comes back (auth/email_verification.py).
--
-- A row is one address being confirmed for one account. `purpose`:
--   registration  the address the account was created with; the account is
--                 held at the door until this row has `verified_at`
--   change        a new address asked for from Settings; the account keeps
--                 its old address until this row has `verified_at`
-- A verified row is kept: it is the record that the address was confirmed and
-- when. The code is stored as a keyed hash and removed once used.
--
-- An account with no row at all predates this table. It is not held at the
-- door, and is reported as unverified.
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS email_verifications (
    id            BIGSERIAL PRIMARY KEY,
    user_id       BIGINT NOT NULL REFERENCES app_users(id) ON DELETE CASCADE,
    email         TEXT NOT NULL,
    purpose       TEXT NOT NULL DEFAULT 'registration',
    code_hash     TEXT,
    attempts      INTEGER NOT NULL DEFAULT 0,
    sends         INTEGER NOT NULL DEFAULT 0,
    window_start  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    expires_at    TIMESTAMPTZ,
    last_sent_at  TIMESTAMPTZ,
    verified_at   TIMESTAMPTZ,
    verified_via  TEXT,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT email_verifications_purpose_check CHECK (purpose IN ('registration', 'change'))
);

-- ---------------------------------------------------------------------------
-- Sign-in attempts against addresses that have no account
--
-- An account locks for a while after repeated wrong passwords. If only real
-- accounts did that, the lockout itself would say which addresses have one.
-- So an address with no account is counted too, and locks the same way
-- (auth/throttle.py). The address is never stored: the key is a keyed hash of
-- it, and rows are removed a day after they were last touched.
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS login_throttle (
    key_hash         TEXT PRIMARY KEY,
    failed_attempts  INTEGER NOT NULL DEFAULT 0,
    locked_until     TIMESTAMPTZ,
    updated_at       TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS login_throttle_updated_idx ON login_throttle (updated_at);

-- One address being confirmed per account and purpose at a time.
CREATE UNIQUE INDEX IF NOT EXISTS email_verifications_pending_idx
    ON email_verifications (user_id, purpose) WHERE verified_at IS NULL;
-- Resolving a session asks "is this account held at the door?" on every request.
CREATE INDEX IF NOT EXISTS email_verifications_user_idx ON email_verifications (user_id);
