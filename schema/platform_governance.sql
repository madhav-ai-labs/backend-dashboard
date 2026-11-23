-- ---------------------------------------------------------------------------
-- Command Center governance: who among the staff may do what, what a second
-- person must agree to, and what a short-lived privilege looks like.
--
-- Apply with the other files in this folder. Re-runnable.
--
-- What this does NOT do: it does not replace `platform_staff`. That table
-- stays the record of who is staff at all, and its `role` column ('staff' or
-- 'admin') stays the answer when a person has no explicit role assignment
-- here. Everything below is additive, so a deployment that has not applied
-- this file behaves exactly as it did before.
-- ---------------------------------------------------------------------------

-- ---------------------------------------------------------------------------
-- Role templates
-- ---------------------------------------------------------------------------
-- The specification names Root Owner, Super Admin, Operations, Support,
-- Engineer, Security, Billing and Auditor. They are templates, not fixed
-- universal powers: the capabilities each one holds are rows in
-- `platform_role_capabilities` and may be edited. Nothing in the engine reads
-- a role *name* to make a decision — it reads the capabilities — which is the
-- same rule the organization-side roles already follow.
CREATE TABLE IF NOT EXISTS platform_roles (
    id              BIGSERIAL PRIMARY KEY,
    role_uid        UUID NOT NULL DEFAULT gen_random_uuid(),
    key             TEXT NOT NULL,
    name            TEXT NOT NULL,
    description     TEXT,

    -- A protected role may not be edited or assigned by ordinary means; only
    -- the root governance path touches it. This is what stops an ordinary
    -- Super Admin from minting another Root Owner.
    protected       BOOLEAN NOT NULL DEFAULT FALSE,
    built_in        BOOLEAN NOT NULL DEFAULT FALSE,

    created_by      BIGINT REFERENCES app_users(id) ON DELETE SET NULL,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE UNIQUE INDEX IF NOT EXISTS platform_roles_key_idx ON platform_roles (key);
CREATE UNIQUE INDEX IF NOT EXISTS platform_roles_uid_idx ON platform_roles (role_uid);

-- One row per capability a role holds. A row, not a JSON array, so a single
-- capability can be granted or taken away without rewriting the set, and so
-- "who can approve a refund" is a query rather than a scan.
CREATE TABLE IF NOT EXISTS platform_role_capabilities (
    role_id         BIGINT NOT NULL REFERENCES platform_roles(id) ON DELETE CASCADE,
    capability      TEXT NOT NULL,
    granted_by      BIGINT REFERENCES app_users(id) ON DELETE SET NULL,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (role_id, capability)
);

-- Who holds which role. A person may hold more than one; the capabilities add
-- up. An assignment may expire, which is how a temporary Operations role ends
-- without anyone remembering to remove it.
CREATE TABLE IF NOT EXISTS platform_staff_roles (
    id              BIGSERIAL PRIMARY KEY,
    user_id         BIGINT NOT NULL REFERENCES app_users(id) ON DELETE CASCADE,
    role_id         BIGINT NOT NULL REFERENCES platform_roles(id) ON DELETE CASCADE,
    assigned_by     BIGINT REFERENCES app_users(id) ON DELETE SET NULL,
    reason          TEXT,
    expires_at      TIMESTAMPTZ,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE UNIQUE INDEX IF NOT EXISTS platform_staff_roles_pair_idx
    ON platform_staff_roles (user_id, role_id);
-- No `NOW()` in the predicate: PostgreSQL requires an index predicate to be
-- immutable, and a partial index on "not yet expired" would silently become
-- wrong as time passed even if it were allowed. The index covers the person;
-- the read applies the expiry.
CREATE INDEX IF NOT EXISTS platform_staff_roles_user_idx
    ON platform_staff_roles (user_id, expires_at);

-- What one person actually holds, resolved. A role is a convenience for
-- granting a set at once; this table is what the engine reads, so "why can
-- this person suspend an account" has one answer with a name and a reason
-- attached to it.
--
-- `source` says where the grant came from: 'role' when it was expanded from a
-- role assignment, 'direct' when someone granted this one capability, and
-- 'elevation' when it was borrowed for a while.
CREATE TABLE IF NOT EXISTS platform_capability_grants (
    id              BIGSERIAL PRIMARY KEY,
    user_id         BIGINT NOT NULL REFERENCES app_users(id) ON DELETE CASCADE,
    capability      TEXT NOT NULL,

    -- A grant may be bound to one customer, so a support engineer handling one
    -- firm's incident does not thereby hold the power across every tenant.
    -- NULL means platform-wide.
    organization_id BIGINT REFERENCES organizations(id) ON DELETE CASCADE,

    source          TEXT NOT NULL DEFAULT 'direct'
                    CHECK (source IN ('role', 'direct', 'elevation')),
    role_id         BIGINT REFERENCES platform_roles(id) ON DELETE CASCADE,
    elevation_id    BIGINT,

    reason          TEXT,
    granted_by      BIGINT NOT NULL REFERENCES app_users(id) ON DELETE RESTRICT,
    granted_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    expires_at      TIMESTAMPTZ,
    revoked_at      TIMESTAMPTZ,
    revoked_by      BIGINT REFERENCES app_users(id) ON DELETE SET NULL,

    -- Nobody grants themselves a capability. This is the rule that makes
    -- "no administrator may grant themselves greater permissions" real rather
    -- than aspirational, and it is a plain same-row CHECK, so no bug, retry or
    -- service identity gets around it. Even the root owner must ask someone.
    CONSTRAINT grant_no_self_grant CHECK (granted_by <> user_id),
    -- A borrowed capability is never permanent.
    CONSTRAINT grant_elevation_expires
        CHECK (source <> 'elevation' OR expires_at IS NOT NULL),
    -- A grant that came from a role says which role.
    CONSTRAINT grant_role_named
        CHECK (source <> 'role' OR role_id IS NOT NULL)
);
-- Grants do not stack: one live row per person, capability and scope. Expiry is
-- left out of the index because PostgreSQL cannot index NOW(); the read applies
-- it, the same way `support_grants_active_idx` does.
CREATE UNIQUE INDEX IF NOT EXISTS platform_capability_grants_live_idx
    ON platform_capability_grants (user_id, capability, COALESCE(organization_id, 0))
    WHERE revoked_at IS NULL;
CREATE INDEX IF NOT EXISTS platform_capability_grants_user_idx
    ON platform_capability_grants (user_id) WHERE revoked_at IS NULL;

-- ---------------------------------------------------------------------------
-- Approvals: the second person
-- ---------------------------------------------------------------------------
-- Generalized from `support_grants`, which has carried a two-person rule in
-- production and is the pattern worth copying rather than reinventing.
--
-- Three things make an approval mean something, and all three are enforced
-- here rather than only in Python:
--
--   1. The approver is not the requester  -- the CHECK below, and the UPDATE
--      that records a decision also carries a `requested_by <> actor` test in
--      its WHERE clause, so the database refuses rather than the application.
--      (Written out in words on purpose: a literal placeholder in a comment
--      makes this file unapplyable through `db.execute`, which interpolates.)
--   2. The approval is bound to the exact action  -- `payload_hash`. Changing
--      so much as the amount of a refund changes the hash, and the executing
--      code recomputes it and refuses a mismatch. A stale approval cannot
--      authorize a modified action.
--   3. The approval expires  -- and the expiry is read in the WHERE clause of
--      every lookup, never trusted to a sweeper, for the same reason support
--      grants are: a sweeper that never runs must not extend an approval.
CREATE TABLE IF NOT EXISTS approval_requests (
    id              BIGSERIAL PRIMARY KEY,
    approval_uid    UUID NOT NULL DEFAULT gen_random_uuid(),

    -- The capability being exercised, e.g. 'platform.refund.request'. Named,
    -- not free text, so "what needs approving" is a registry decision.
    capability      TEXT NOT NULL,
    -- A stable name for the operation the payload describes, e.g.
    -- 'billing.refund'. The executor dispatches on this.
    action          TEXT NOT NULL,

    payload         JSONB NOT NULL,

    -- The binding between the approval and the exact action it approved.
    --
    -- Derived by a trigger, never supplied by the application — see
    -- `fn_approval_hash` below. A generated column was the first choice and
    -- PostgreSQL refuses it: `payload::text` is *stable*, not immutable,
    -- because `jsonb` output can depend on session settings, and a generation
    -- expression must be immutable. A trigger may call a stable function, and
    -- gives the same guarantee that matters: there is no code path by which a
    -- hash can disagree with its payload, because whatever the application
    -- sends is overwritten.
    --
    -- The executor recomputes this over the payload it is *about to run* and
    -- the consuming UPDATE matches on it. One byte different and no row
    -- matches, so nothing executes: a stale approval cannot authorize a
    -- modified action.
    payload_hash    TEXT NOT NULL DEFAULT '',

    -- What is being acted on, for display and for the audit trail. Opaque:
    -- never a document name, a matter title or a client.
    target_type     TEXT,
    target_id       TEXT,
    organization_id BIGINT REFERENCES organizations(id) ON DELETE CASCADE,

    requested_by    BIGINT NOT NULL REFERENCES app_users(id) ON DELETE CASCADE,
    reason          TEXT NOT NULL,
    -- What this will do, in the requester's own words. Separate from `reason`
    -- because an approver needs both: why it is being asked for, and what
    -- happens if they agree. A card showing only the first is asking someone
    -- to agree to something they have not been told.
    impact_summary  TEXT,
    risk            TEXT NOT NULL DEFAULT 'normal'
                    CHECK (risk IN ('low', 'normal', 'high', 'critical')),

    status          TEXT NOT NULL DEFAULT 'requested'
                    CHECK (status IN ('requested', 'approved', 'rejected',
                                      'executed', 'failed', 'expired', 'cancelled')),

    decided_by      BIGINT REFERENCES app_users(id) ON DELETE SET NULL,
    decided_at      TIMESTAMPTZ,
    decision_reason TEXT,

    -- Set when the approved action actually ran, with its outcome. An approval
    -- that was never executed is visibly different from one that was.
    executed_at     TIMESTAMPTZ,
    execution_ref   TEXT,
    execution_error TEXT,

    expires_at      TIMESTAMPTZ NOT NULL,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),

    -- Nobody approves their own request. The database says so too, because a
    -- separation-of-duties rule that lives only in application code is one
    -- refactor away from being gone.
    CONSTRAINT approval_no_self_decision
        CHECK (decided_by IS NULL OR decided_by <> requested_by),
    -- A decision has a decider and a time, or it has neither.
    -- A decision is proved by its **timestamp**, not by the decider's row
    -- still existing. `decided_by` carries ON DELETE SET NULL, so erasing the
    -- account of anybody who had decided an approval nulled it, left
    -- `decided_at` set, and the equality refused the delete.
    --
    -- This is the third instance of one trap, and the one that got away:
    -- `platform_commercial.sql` had the identical shape on
    -- `refund_decision_complete` and `grant_revoke_complete` and both were
    -- fixed, and `scratchpad/erasure_check.py` was written to catch exactly
    -- this — but it excludes this file, because the stub tables a sandbox
    -- builds do not satisfy `platform_roles`. A suite with a gap is how a
    -- fourth one would hide, so the probe below the exclusion list now says
    -- which files went unprobed.
    CONSTRAINT approval_decision_complete
        CHECK (decided_by IS NULL OR decided_at IS NOT NULL)
);
CREATE UNIQUE INDEX IF NOT EXISTS approval_requests_uid_idx ON approval_requests (approval_uid);
CREATE INDEX IF NOT EXISTS approval_requests_open_idx
    ON approval_requests (status, expires_at) WHERE status = 'requested';
CREATE INDEX IF NOT EXISTS approval_requests_requester_idx
    ON approval_requests (requested_by, created_at DESC);
CREATE INDEX IF NOT EXISTS approval_requests_org_idx
    ON approval_requests (organization_id, created_at DESC);

-- The hash is the database's to compute, not the caller's.
--
-- Whatever `payload_hash` an INSERT supplies is discarded and replaced. That
-- is the whole mechanism: an application cannot store a hash that disagrees
-- with its payload even by mistake, so "this approval covers this exact
-- action" needs no trust in the caller.
--
-- Recomputed on UPDATE too, although the trigger below makes the payload
-- unchangeable — belt and braces, and it costs one hash per write.
CREATE OR REPLACE FUNCTION fn_approval_hash() RETURNS trigger AS $$
BEGIN
    NEW.payload_hash := encode(sha256(convert_to(
        NEW.action || E'\x1f' || NEW.payload::text, 'UTF8')), 'hex');
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_approval_hash ON approval_requests;
CREATE TRIGGER trg_approval_hash
    BEFORE INSERT OR UPDATE ON approval_requests
    FOR EACH ROW EXECUTE FUNCTION fn_approval_hash();

-- An approval's subject is frozen the moment it is raised.
--
-- The specification asks that changing the action payload invalidate the
-- approval. This is that rule in its strongest form: the payload cannot be
-- changed at all, so there is nothing to invalidate. A different action is a
-- different request, raised and approved on its own merits.
--
-- The status, the decision and the execution record are all still writable —
-- those are what an approval's life consists of. Only what is being approved
-- is immutable.
CREATE OR REPLACE FUNCTION fn_approval_requests_frozen() RETURNS trigger AS $$
BEGIN
    IF NEW.action          IS DISTINCT FROM OLD.action
    OR NEW.capability      IS DISTINCT FROM OLD.capability
    OR NEW.payload         IS DISTINCT FROM OLD.payload
    OR NEW.target_type     IS DISTINCT FROM OLD.target_type
    OR NEW.target_id       IS DISTINCT FROM OLD.target_id
    OR NEW.organization_id IS DISTINCT FROM OLD.organization_id
    OR NEW.requested_by    IS DISTINCT FROM OLD.requested_by THEN
        RAISE EXCEPTION
            'What an approval approves cannot be changed. Raise a new request instead.';
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_approval_requests_frozen ON approval_requests;
CREATE TRIGGER trg_approval_requests_frozen
    BEFORE UPDATE ON approval_requests
    FOR EACH ROW EXECUTE FUNCTION fn_approval_requests_frozen();

-- Every read and write of an approval, including the ones that were refused.
-- Separate from `audit_events` on purpose: this is the approval's own story,
-- shown on its card, while the audit chain is the platform-wide record.
CREATE TABLE IF NOT EXISTS approval_events (
    id              BIGSERIAL PRIMARY KEY,
    approval_id     BIGINT NOT NULL REFERENCES approval_requests(id) ON DELETE CASCADE,
    event           TEXT NOT NULL,
    actor_id        BIGINT REFERENCES app_users(id) ON DELETE SET NULL,
    detail          TEXT,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS approval_events_approval_idx
    ON approval_events (approval_id, created_at);

-- ---------------------------------------------------------------------------
-- Just-in-time privilege
-- ---------------------------------------------------------------------------
-- A member of staff borrows a capability for a short while, with a reason, and
-- gives it back automatically. The expiry is read in the WHERE clause of the
-- lookup, so an elevation cannot outlive its window even if nothing sweeps.
CREATE TABLE IF NOT EXISTS privilege_elevations (
    id              BIGSERIAL PRIMARY KEY,
    elevation_uid   UUID NOT NULL DEFAULT gen_random_uuid(),
    user_id         BIGINT NOT NULL REFERENCES app_users(id) ON DELETE CASCADE,

    -- Exactly which capabilities, never "admin for an hour".
    capabilities    TEXT[] NOT NULL,
    reason          TEXT NOT NULL,
    incident_ref    TEXT,

    status          TEXT NOT NULL DEFAULT 'requested'
                    CHECK (status IN ('requested', 'active', 'rejected', 'revoked', 'expired')),
    approved_by     BIGINT REFERENCES app_users(id) ON DELETE SET NULL,
    approved_at     TIMESTAMPTZ,
    revoked_by      BIGINT REFERENCES app_users(id) ON DELETE SET NULL,
    revoked_at      TIMESTAMPTZ,

    expires_at      TIMESTAMPTZ NOT NULL,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),

    CONSTRAINT elevation_no_self_approval
        CHECK (approved_by IS NULL OR approved_by <> user_id),
    -- `cardinality`, not `array_length`: for an empty array `array_length(a,1)`
    -- is NULL rather than 0, a CHECK that evaluates to NULL passes, and an
    -- elevation granting nothing would have been accepted. Verified, not
    -- assumed — the first version of this constraint did accept one.
    CONSTRAINT elevation_has_capabilities
        CHECK (cardinality(capabilities) >= 1)
);
CREATE UNIQUE INDEX IF NOT EXISTS privilege_elevations_uid_idx
    ON privilege_elevations (elevation_uid);
-- One live elevation per person: a second concurrent borrow would make "what
-- can this person do right now" unanswerable.
CREATE UNIQUE INDEX IF NOT EXISTS privilege_elevations_live_idx
    ON privilege_elevations (user_id) WHERE status IN ('requested', 'active');

-- ---------------------------------------------------------------------------
-- Step-up: proof that the person at the keyboard is still the account holder
-- ---------------------------------------------------------------------------
-- A row is written when someone re-enters their password or a TOTP code. A
-- sensitive action looks for a row newer than its window. Rows are kept after
-- expiry because "they were asked, and they answered, at this time" is part of
-- the record of a sensitive action; `orchestration/maintenance.py` prunes old
-- ones.
CREATE TABLE IF NOT EXISTS step_up_events (
    id              BIGSERIAL PRIMARY KEY,
    user_id         BIGINT NOT NULL REFERENCES app_users(id) ON DELETE CASCADE,
    method          TEXT NOT NULL CHECK (method IN ('password', 'totp', 'backup_code')),
    -- The capability it was collected for. A step-up taken to export the audit
    -- log does not also authorize suspending an account: the lookup matches on
    -- this column, so one proof buys one kind of action.
    capability      TEXT,
    session_uid     TEXT,

    -- Single use. Without this, one password entry would authorize every
    -- sensitive action of that kind until the window closed, which is a
    -- different and much weaker promise than "confirm who you are to do this".
    consumed_at     TIMESTAMPTZ,
    consumed_for    TEXT,

    expires_at      TIMESTAMPTZ NOT NULL,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),

    CONSTRAINT step_up_window CHECK (expires_at > created_at),
    -- A ceiling, not a default: the TTL is configurable, but no configuration
    -- can turn a step-up into a session.
    CONSTRAINT step_up_short CHECK (expires_at <= created_at + INTERVAL '15 minutes')
);
-- Only the unspent ones are worth finding.
CREATE INDEX IF NOT EXISTS step_up_events_live_idx
    ON step_up_events (user_id, capability, expires_at DESC) WHERE consumed_at IS NULL;

-- Columns added after this file was first written. `CREATE TABLE IF NOT EXISTS`
-- above does nothing when the table already exists — including adding a column
-- to it — so a deployment that applied the earlier version needs these. Same
-- lesson `document_format.sql` learned.
ALTER TABLE step_up_events ADD COLUMN IF NOT EXISTS consumed_at TIMESTAMPTZ;
ALTER TABLE step_up_events ADD COLUMN IF NOT EXISTS consumed_for TEXT;

-- ---------------------------------------------------------------------------
-- Seed the built-in role templates
-- ---------------------------------------------------------------------------
-- Capabilities are attached by `Backend/authz/platform_roles.py::seed()`, not
-- here, so that the one list of what a role may do lives beside the one list
-- of what capabilities exist. A name here with no capabilities is a role that
-- can do nothing, which is the safe direction to fail.
INSERT INTO platform_roles (key, name, description, protected, built_in) VALUES
    ('root_owner',   'Root Owner',       'Protected root governance. Only this role changes root-level roles.', TRUE,  TRUE),
    ('super_admin',  'Super Admin',      'Full administration short of root governance.',                       FALSE, TRUE),
    ('operations',   'Operations Admin', 'Day-to-day platform operations: jobs, incidents, provisioning.',      FALSE, TRUE),
    ('support',      'Support Admin',    'Customer support with metadata-only diagnostics.',                    FALSE, TRUE),
    ('engineer',     'Engineer',         'Technical diagnostics, jobs and AI operations proposals.',            FALSE, TRUE),
    ('security',     'Security Admin',   'Security events, restrictions and session revocation.',               FALSE, TRUE),
    ('billing',      'Billing Admin',    'Commercial administration; refunds are requested, not approved.',     FALSE, TRUE),
    ('auditor',      'Analyst / Auditor', 'Read-only across the operational record.',                           FALSE, TRUE)
ON CONFLICT (key) DO NOTHING;
