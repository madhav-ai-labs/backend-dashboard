-- Data export: a durable, expiring artifact with an audited download.
--
-- `GET /account/export` already answered with a JSON document, synchronously
-- and permission-correctly. That stays. What it could not do is what an
-- enterprise customer actually needs: a scoped export of a whole workspace,
-- built once, downloadable a limited number of times, expiring on its own, and
-- recorded — including who downloaded it and when.
--
-- What an export never contains: another organization's data (every item is
-- filtered through the same `export` verb the engine uses), content the caller
-- could not open item by item, or the audit trail (unless the organization's
-- policy explicitly enables it).
--
-- The file lives under `storage/exports/<organization>/` and is removed when
-- the row expires, so an export is not a copy of a customer's work sitting on
-- disk indefinitely.
--
-- Idempotent: safe to run repeatedly.

CREATE TABLE IF NOT EXISTS export_jobs (
    id               BIGSERIAL PRIMARY KEY,
    export_uid       UUID NOT NULL DEFAULT gen_random_uuid(),
    organization_id  BIGINT NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,
    requested_by     BIGINT REFERENCES app_users(id) ON DELETE SET NULL,

    -- own: the caller's own things. context: everything in this workspace they
    -- may export. matters: a named subset.
    scope            TEXT NOT NULL DEFAULT 'context' CHECK (scope IN ('own', 'context', 'matters')),
    matter_uids      TEXT[] NOT NULL DEFAULT '{}',
    format           TEXT NOT NULL DEFAULT 'json' CHECK (format IN ('json', 'zip')),

    status           TEXT NOT NULL DEFAULT 'pending'
                     CHECK (status IN ('pending', 'running', 'ready', 'failed', 'expired')),

    -- Counts, never content: what the export contains, for the screen and for
    -- the audit record.
    item_counts      JSONB NOT NULL DEFAULT '{}'::jsonb,
    file_path        TEXT,
    sha256           TEXT,
    size_bytes       BIGINT NOT NULL DEFAULT 0,

    -- A download link that works forever is a copy of the customer's data that
    -- nobody is watching.
    expires_at       TIMESTAMPTZ,
    max_downloads    INTEGER NOT NULL DEFAULT 5 CHECK (max_downloads > 0),
    downloads        INTEGER NOT NULL DEFAULT 0,
    last_download_at TIMESTAMPTZ,

    error            TEXT,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    started_at       TIMESTAMPTZ,
    finished_at      TIMESTAMPTZ
);

CREATE UNIQUE INDEX IF NOT EXISTS export_jobs_uid_idx ON export_jobs (export_uid);

CREATE INDEX IF NOT EXISTS export_jobs_org_idx
    ON export_jobs (organization_id, created_at DESC);

-- What the sweeper collects: a ready export whose time is up.
CREATE INDEX IF NOT EXISTS export_jobs_expiring_idx
    ON export_jobs (expires_at) WHERE status = 'ready';

-- The monthly allowance is counted from this.
CREATE INDEX IF NOT EXISTS export_jobs_recent_idx
    ON export_jobs (organization_id, requested_by, created_at);
