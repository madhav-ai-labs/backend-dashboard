-- Support and break-glass access: an emergency mechanism, not a backdoor.
--
-- Madhav.ai staff have no standing access to customer data. When an incident
-- genuinely needs it, one platform admin REQUESTS scoped, time-limited access
-- and a DIFFERENT platform admin APPROVES it. Everything about it is recorded:
-- who asked, who approved, what scope, for how long, what was reached, and
-- when it ended.
--
--     requested ──► approved ──► active ──► expired
--          │             │          │
--          └── rejected  └──────────┴──► revoked
--
-- Three rules this schema exists to enforce rather than document:
--
-- 1. **No self-approval.** `support_grants_no_self_approval` is a CHECK, so it
--    cannot be bypassed by a second session, a retry, or a bug in a service.
-- 2. **Never unlimited.** `expires_at` is NOT NULL, and expiry is enforced on
--    every read (`status = 'active' AND expires_at > NOW()`), so a dead sweeper
--    cannot extend anybody's access.
-- 3. **One live grant per (staff, organization, kind)**, so access cannot be
--    quietly stacked up from several requests.
--
-- The emergency path (`kind = 'emergency'`) exists for the case where the
-- second admin is unavailable and customer data or availability is at
-- immediate risk. It is deliberately worse to use: minutes rather than hours,
-- a mandatory incident reference, and `review_required` set, which a different
-- admin must clear afterwards.
--
-- Idempotent: safe to run repeatedly.

CREATE TABLE IF NOT EXISTS support_grants (
    id                 BIGSERIAL PRIMARY KEY,
    grant_uid          UUID NOT NULL DEFAULT gen_random_uuid(),

    -- support:     read-only diagnostics (access review, audit, members, jobs)
    -- break_glass: adds administration, to un-break a locked-out customer
    -- emergency:   break_glass without the second approver, very short-lived
    kind               TEXT NOT NULL CHECK (kind IN ('support', 'break_glass', 'emergency')),
    status             TEXT NOT NULL DEFAULT 'requested'
                       CHECK (status IN ('requested', 'approved', 'active', 'rejected', 'revoked', 'expired')),

    -- Exactly which customer, and optionally which matter. An incident about
    -- one matter does not need the whole organization.
    organization_id    BIGINT NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,
    matter_id          BIGINT,
    resource_type      TEXT,
    resource_id        BIGINT,

    requested_by       BIGINT NOT NULL REFERENCES app_users(id) ON DELETE RESTRICT,
    approved_by        BIGINT REFERENCES app_users(id) ON DELETE RESTRICT,
    revoked_by         BIGINT REFERENCES app_users(id) ON DELETE SET NULL,

    reason             TEXT NOT NULL,
    incident_ref       TEXT,
    -- What was asked for, and what was granted. Separate, because an approver
    -- may grant less than was requested.
    requested_capabilities TEXT[] NOT NULL DEFAULT '{}',
    granted_capabilities   TEXT[] NOT NULL DEFAULT '{}',
    -- Write and export are asked for explicitly and approved explicitly;
    -- read-only is the default for every kind.
    write_requested    BOOLEAN NOT NULL DEFAULT false,
    export_requested   BOOLEAN NOT NULL DEFAULT false,

    created_at         TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    approved_at        TIMESTAMPTZ,
    activated_at       TIMESTAMPTZ,
    -- Never null: access without an end is not time-limited access.
    expires_at         TIMESTAMPTZ NOT NULL,
    revoked_at         TIMESTAMPTZ,

    -- The emergency path is flagged for mandatory post-incident review, which
    -- a different admin clears.
    review_required    BOOLEAN NOT NULL DEFAULT false,
    reviewed_by        BIGINT REFERENCES app_users(id) ON DELETE SET NULL,
    reviewed_at        TIMESTAMPTZ,
    review_note        TEXT,

    CONSTRAINT support_grants_no_self_approval CHECK (approved_by IS NULL OR approved_by <> requested_by),
    CONSTRAINT support_grants_emergency_needs_incident
        CHECK (kind <> 'emergency' OR (incident_ref IS NOT NULL AND length(incident_ref) > 0))
);

CREATE UNIQUE INDEX IF NOT EXISTS support_grants_uid_idx ON support_grants (grant_uid);

-- One live grant per (staff, organization, kind): access is not stackable.
CREATE UNIQUE INDEX IF NOT EXISTS support_grants_active_idx
    ON support_grants (organization_id, requested_by, kind)
    WHERE status IN ('requested', 'approved', 'active');

-- The lookup on every support request: this staff member's live grants.
CREATE INDEX IF NOT EXISTS support_grants_live_idx
    ON support_grants (requested_by, status, expires_at);

-- What still needs reviewing after an emergency.
CREATE INDEX IF NOT EXISTS support_grants_review_idx
    ON support_grants (review_required) WHERE review_required = true AND reviewed_at IS NULL;

-- Every use of a grant. Separate from `audit_events` (which also records it, in
-- both the platform's chain and the customer's) because this is the record a
-- post-incident review reads: one grant, everything that was touched under it.
CREATE TABLE IF NOT EXISTS support_access_events (
    id             BIGSERIAL PRIMARY KEY,
    grant_id       BIGINT NOT NULL REFERENCES support_grants(id) ON DELETE CASCADE,
    event          TEXT NOT NULL,
    action         TEXT,
    resource_type  TEXT,
    resource_id    TEXT,
    detail         TEXT,
    actor_id       BIGINT REFERENCES app_users(id) ON DELETE SET NULL,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS support_access_events_grant_idx
    ON support_access_events (grant_id, created_at);
