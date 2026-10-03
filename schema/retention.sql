-- Retention, deletion and legal hold.
--
-- A legal-tech platform deletes almost nothing by accident and nothing by
-- timer. Three separate ideas live here, and the whole point is that they stay
-- separate from billing and from access:
--
--   RETENTION STATE   active ─► archived ─► marked_for_deletion ─► deleted
--                        ▲          │              │
--                        └──────────┴──────────────┘   (restore)
--
--   LEGAL HOLD        active | released — outranks every retention rule
--
--   PURGE             the only destructive operation, and it refuses under a
--                     hold, before `purge_after`, or without an explicit act
--
-- What `deleted` means here: the **payload is purged and the row is kept as a
-- tombstone**. Never a hard DELETE of a matter — the audit trail must still
-- resolve what happened and to what, and a legal-tech audit trail that points
-- at vanished rows is not an audit trail.
--
-- An expired contract marks NOTHING for deletion. Entitlement state and
-- retention state are different axes, and coupling them is how a billing
-- problem becomes data loss.
--
-- Idempotent: safe to run repeatedly.

-- ---------------------------------------------------------------------------
-- Retention
-- ---------------------------------------------------------------------------

-- The schedule: who put this item where, why, and when it may be purged.
-- One row per item; the per-table `retention_state` column below mirrors it so
-- the authorization engine and its list SQL stay a cheap column read.
CREATE TABLE IF NOT EXISTS retention_states (
    resource_type    TEXT NOT NULL,
    resource_id      BIGINT NOT NULL,
    organization_id  BIGINT NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,
    state            TEXT NOT NULL DEFAULT 'active'
                     CHECK (state IN ('active', 'archived', 'marked_for_deletion', 'deleted')),
    reason           TEXT NOT NULL DEFAULT '',
    -- The earliest moment a purge may run. NULL means "not scheduled", and a
    -- purge refuses to run without it.
    purge_after      TIMESTAMPTZ,
    scheduled_by     BIGINT REFERENCES app_users(id) ON DELETE SET NULL,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (resource_type, resource_id)
);

CREATE INDEX IF NOT EXISTS retention_states_org_idx
    ON retention_states (organization_id, state);

-- What the purge sweep claims. Partial, so the sweep never scans the table.
CREATE INDEX IF NOT EXISTS retention_states_due_idx
    ON retention_states (purge_after) WHERE state = 'marked_for_deletion';

-- Organization-level retention: what happens to a whole workspace after its
-- relationship ends. Deliberately a schedule and not an action.
ALTER TABLE organizations ADD COLUMN IF NOT EXISTS retention_state TEXT NOT NULL DEFAULT 'active';
ALTER TABLE organizations ADD COLUMN IF NOT EXISTS retention_purge_after TIMESTAMPTZ;

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'organizations_retention_state_check') THEN
        ALTER TABLE organizations ADD CONSTRAINT organizations_retention_state_check
            CHECK (retention_state IN ('active', 'archived', 'marked_for_deletion', 'deleted'));
    END IF;
END $$;

-- The mirror the engine reads. One column on each workspace table, written only
-- by `retention/service.py` in the same transaction as the schedule above.
DO $$
DECLARE
    t TEXT;
BEGIN
    FOREACH t IN ARRAY ARRAY['workspace_matters', 'workspace_documents', 'workspace_artifacts',
                             'workspace_sessions', 'workspace_events']
    LOOP
        EXECUTE format('ALTER TABLE %I ADD COLUMN IF NOT EXISTS retention_state TEXT NOT NULL DEFAULT %L',
                       t, 'active');
        EXECUTE format('CREATE INDEX IF NOT EXISTS %I ON %I (organization_id) WHERE retention_state <> %L',
                       t || '_retention_idx', t, 'active');
    END LOOP;
END $$;

-- ---------------------------------------------------------------------------
-- Legal hold
-- ---------------------------------------------------------------------------

-- A preservation obligation. While one is active over an item, nothing deletes
-- or purges it — not retention, not termination, not a platform operator.
CREATE TABLE IF NOT EXISTS legal_holds (
    id               BIGSERIAL PRIMARY KEY,
    hold_uid         UUID NOT NULL DEFAULT gen_random_uuid(),
    organization_id  BIGINT NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,
    title            TEXT NOT NULL,
    reason           TEXT NOT NULL DEFAULT '',
    -- A matter-wide hold (the realistic granularity) or, with rows in
    -- legal_hold_items, specific resources.
    matter_id        BIGINT,
    reference        TEXT,
    status           TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'released')),
    -- NULL = until released. A hold with an end date releases itself.
    until            TIMESTAMPTZ,
    placed_by        BIGINT REFERENCES app_users(id) ON DELETE SET NULL,
    placed_at        TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    released_by      BIGINT REFERENCES app_users(id) ON DELETE SET NULL,
    released_at      TIMESTAMPTZ,
    release_reason   TEXT
);

CREATE UNIQUE INDEX IF NOT EXISTS legal_holds_uid_idx ON legal_holds (hold_uid);
CREATE INDEX IF NOT EXISTS legal_holds_org_idx ON legal_holds (organization_id, status);
CREATE INDEX IF NOT EXISTS legal_holds_matter_idx
    ON legal_holds (matter_id) WHERE status = 'active';

CREATE TABLE IF NOT EXISTS legal_hold_items (
    hold_id        BIGINT NOT NULL REFERENCES legal_holds(id) ON DELETE CASCADE,
    resource_type  TEXT NOT NULL,
    resource_id    BIGINT NOT NULL,
    added_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (hold_id, resource_type, resource_id)
);

CREATE INDEX IF NOT EXISTS legal_hold_items_resource_idx
    ON legal_hold_items (resource_type, resource_id);

-- The matter's own mirror, so every resolver (which already joins the matter)
-- carries the hold at no extra query.
ALTER TABLE workspace_matters ADD COLUMN IF NOT EXISTS legal_hold_id BIGINT;
ALTER TABLE workspace_matters ADD COLUMN IF NOT EXISTS legal_hold_until TIMESTAMPTZ;

-- ---------------------------------------------------------------------------
-- Tombstones
-- ---------------------------------------------------------------------------

-- What a purge leaves behind. The row it purged keeps existing (so audit still
-- resolves it); this records that the payload is gone, who did it and under
-- what schedule — the evidence that a deletion was authorized and bounded.
CREATE TABLE IF NOT EXISTS purge_tombstones (
    id               BIGSERIAL PRIMARY KEY,
    organization_id  BIGINT NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,
    resource_type    TEXT NOT NULL,
    resource_id      BIGINT NOT NULL,
    resource_uid     TEXT,
    -- What was removed, in counts: bytes, chunks, embeddings. Never content.
    removed          JSONB NOT NULL DEFAULT '{}'::jsonb,
    reason           TEXT NOT NULL DEFAULT '',
    purged_by        BIGINT REFERENCES app_users(id) ON DELETE SET NULL,
    purged_at        TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS purge_tombstones_org_idx
    ON purge_tombstones (organization_id, purged_at DESC);
CREATE UNIQUE INDEX IF NOT EXISTS purge_tombstones_resource_idx
    ON purge_tombstones (resource_type, resource_id);
