-- Commercial layer: plan catalogue, entitlements, subscriptions, contracts,
-- and provisioning runs.
--
-- WHY THIS IS SEPARATE FROM AUTHORIZATION
--
-- Authorization answers "may this user do this to this resource?". Entitlement
-- answers "what has this customer been contracted to use?". They are different
-- questions with different lifetimes, and conflating them is how a billing
-- problem becomes either an authorization bypass or data loss. So:
--
--   plan_catalogue → plan_versions → billing_subscriptions / commercial_contracts
--                                  → org_entitlements → the engine
--
-- `org_entitlements` is the ONLY table the authorization engine reads from this
-- file, and `Backend/authz/entitlements.py:apply()` is the only writer. Billing
-- never writes it directly (scratchpad/migration_check.py enforces that).
--
-- SEVEN SEPARATE STATES
--
-- billing (subscription/contract status) · entitlement (features, allowances,
-- limits) · access (full/read_only/frozen) · organization lifecycle ·
-- provisioning · user/seat · retention + legal hold. None is derived from
-- another at decision time. An expired contract restricts NEW usage; it never
-- deletes anything and never hides existing work.
--
-- `organizations` and `organization_members` DDL live in the separate schema-v4
-- project, so additions here are idempotent ALTERs, as schema/authorization.sql
-- already does.
--
-- ADVISORY LOCK ORDER (take them in this order, always, or bulk operations
-- will deadlock against each other):
--
--   prov:<run_uid> → seats:org:<id> → billing:sub:<provider_sub_id>
--                  → quota:org:<id> → audit:<tenant>
--
-- Idempotent: safe to run repeatedly.

-- ---------------------------------------------------------------------------
-- Columns on the externally owned organization tables
-- ---------------------------------------------------------------------------

-- The plan this context is on. `plan_type` already existed as free text with no
-- catalogue behind it; `plan_code` is the catalogue key. Both are kept: the
-- orchestration control plane reads the plan for quotas, fair share and SLO,
-- and resolves `COALESCE(plan_code, plan_type)`.
ALTER TABLE organizations ADD COLUMN IF NOT EXISTS plan_code TEXT;

-- Where the organization is in its own life, independent of billing. A
-- half-provisioned organization must never look active.
ALTER TABLE organizations ADD COLUMN IF NOT EXISTS lifecycle_state TEXT NOT NULL DEFAULT 'active';
ALTER TABLE organizations ADD COLUMN IF NOT EXISTS lifecycle_reason TEXT;
ALTER TABLE organizations ADD COLUMN IF NOT EXISTS lifecycle_changed_at TIMESTAMPTZ;
ALTER TABLE organizations ADD COLUMN IF NOT EXISTS lifecycle_changed_by BIGINT;

-- What the current entitlement allows the context to do at all. A read mirror
-- of org_entitlements.access_mode, written in the same transaction, so the
-- engine's per-request context read stays one query.
ALTER TABLE organizations ADD COLUMN IF NOT EXISTS access_mode TEXT NOT NULL DEFAULT 'full';

-- NULL means unlimited. Seat enforcement activates only when this is set, so
-- organizations that predate the commercial layer are never locked out of
-- inviting people by a limit nobody chose.
ALTER TABLE organizations ADD COLUMN IF NOT EXISTS seat_limit INTEGER;

-- The version of `org_entitlements` this mirror reflects. The engine reads the
-- organization row once per request anyway, so carrying the version here lets
-- the full entitlement document be cached in-process and invalidated exactly,
-- with no extra query on the hot path. 0 means "no entitlement row yet", which
-- resolves to the grandfather plan.
ALTER TABLE organizations ADD COLUMN IF NOT EXISTS entitlement_version INTEGER NOT NULL DEFAULT 0;

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'organizations_lifecycle_state_check') THEN
        ALTER TABLE organizations ADD CONSTRAINT organizations_lifecycle_state_check
            CHECK (lifecycle_state IN ('provisioning', 'provisioning_failed', 'ready', 'active',
                                       'suspended', 'archived', 'terminated'));
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'organizations_access_mode_check') THEN
        ALTER TABLE organizations ADD CONSTRAINT organizations_access_mode_check
            CHECK (access_mode IN ('full', 'read_only', 'frozen'));
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'organizations_seat_limit_check') THEN
        ALTER TABLE organizations ADD CONSTRAINT organizations_seat_limit_check
            CHECK (seat_limit IS NULL OR seat_limit >= 0);
    END IF;
END $$;

-- The seat count runs under an advisory lock on every invitation and
-- reactivation, so it gets its own partial index.
CREATE INDEX IF NOT EXISTS organization_members_seat_idx
    ON organization_members (organization_id)
    WHERE status IN ('active', 'suspended') AND seat_status = 'active';

-- ---------------------------------------------------------------------------
-- The plan catalogue — server-controlled, versioned, editable as data
-- ---------------------------------------------------------------------------

-- A plan's identity. Prices and contents live on its versions, never here, so
-- editing commercial terms never rewrites what a plan *is*.
CREATE TABLE IF NOT EXISTS plan_catalogue (
    id             BIGSERIAL PRIMARY KEY,
    plan_code      TEXT NOT NULL UNIQUE,
    name           TEXT NOT NULL,
    description    TEXT NOT NULL DEFAULT '',
    -- Who the plan is for. `legacy` grandfathers contexts that predate the
    -- catalogue; `enterprise` is contract-driven and never self-serve.
    audience       TEXT NOT NULL CHECK (audience IN ('individual', 'firm', 'enterprise', 'platform', 'legacy')),
    status         TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'inactive')),
    -- Whether an authenticated customer may choose it themselves.
    self_serve     BOOLEAN NOT NULL DEFAULT false,
    sort_order     INTEGER NOT NULL DEFAULT 100,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at     TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- One commercial term sheet. Immutable once a subscription references it: a
-- price change is a NEW version, so an existing customer keeps the terms they
-- bought and historical payment records stay readable.
CREATE TABLE IF NOT EXISTS plan_versions (
    id             BIGSERIAL PRIMARY KEY,
    plan_id        BIGINT NOT NULL REFERENCES plan_catalogue(id) ON DELETE CASCADE,
    version        INTEGER NOT NULL,
    status         TEXT NOT NULL DEFAULT 'draft' CHECK (status IN ('draft', 'active', 'superseded')),

    -- Placeholder amounts until Madhav.ai decides its public pricing. Editable
    -- from the platform console; nothing in application code reads a price.
    amount_paise   BIGINT NOT NULL DEFAULT 0 CHECK (amount_paise >= 0),
    currency       TEXT NOT NULL DEFAULT 'INR',
    billing_period TEXT NOT NULL DEFAULT 'none'
                   CHECK (billing_period IN ('none', 'monthly', 'annual', 'one_time', 'custom')),
    -- A per-seat plan multiplies by the subscription's quantity.
    per_seat       BOOLEAN NOT NULL DEFAULT false,
    min_seats      INTEGER NOT NULL DEFAULT 1 CHECK (min_seats >= 1),

    -- What the plan includes: {"features": [...], "allowances": [...],
    -- "limits": {"seats": n|null, "storage_gb": n|null, ...}}. Validated
    -- against authz/registry.py on write, never interpreted by SQL.
    document       JSONB NOT NULL DEFAULT '{}'::jsonb,

    notes          TEXT NOT NULL DEFAULT '',
    created_by     BIGINT REFERENCES app_users(id) ON DELETE SET NULL,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (plan_id, version)
);

-- Exactly one active version per plan: what a new subscription gets.
CREATE UNIQUE INDEX IF NOT EXISTS plan_versions_active_idx
    ON plan_versions (plan_id) WHERE status = 'active';

-- The provider's own identifiers, per environment. `mode` is part of the key so
-- a test plan id can never satisfy a live subscription.
CREATE TABLE IF NOT EXISTS plan_provider_refs (
    id                BIGSERIAL PRIMARY KEY,
    plan_version_id   BIGINT NOT NULL REFERENCES plan_versions(id) ON DELETE CASCADE,
    provider          TEXT NOT NULL DEFAULT 'razorpay',
    mode              TEXT NOT NULL CHECK (mode IN ('test', 'live')),
    provider_plan_id  TEXT NOT NULL,
    created_at        TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (plan_version_id, provider, mode)
);

-- ---------------------------------------------------------------------------
-- Entitlements — the only table in this file the engine reads
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS org_entitlements (
    organization_id  BIGINT PRIMARY KEY REFERENCES organizations(id) ON DELETE CASCADE,
    plan_code        TEXT NOT NULL,
    plan_version_id  BIGINT REFERENCES plan_versions(id) ON DELETE SET NULL,

    -- Where this entitlement came from, so a reduction can be explained.
    source           TEXT NOT NULL CHECK (source IN ('backfill', 'self_serve', 'contract', 'platform', 'default')),
    source_id        BIGINT,

    features         TEXT[] NOT NULL DEFAULT '{}',
    allowances       TEXT[] NOT NULL DEFAULT '{}',
    limits           JSONB NOT NULL DEFAULT '{}'::jsonb,

    -- full: everything the plan allows. read_only: new work is blocked, reading
    -- and export continue. frozen: as read_only, and administration is reduced
    -- to export and audit. NEITHER ever changes the feature set — reducing
    -- features is a plan change, not an access-mode change.
    access_mode      TEXT NOT NULL DEFAULT 'full' CHECK (access_mode IN ('full', 'read_only', 'frozen')),
    -- While set and in the future, a past-due subscription still works.
    grace_until      TIMESTAMPTZ,

    -- Bumped on every write; the compare-and-set that makes concurrent
    -- entitlement changes safe.
    version          INTEGER NOT NULL DEFAULT 1,
    updated_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_by       BIGINT REFERENCES app_users(id) ON DELETE SET NULL
);

-- Every entitlement this organization has ever had, and why it changed.
CREATE TABLE IF NOT EXISTS org_entitlement_versions (
    id               BIGSERIAL PRIMARY KEY,
    organization_id  BIGINT NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,
    version          INTEGER NOT NULL,
    plan_code        TEXT NOT NULL,
    plan_version_id  BIGINT REFERENCES plan_versions(id) ON DELETE SET NULL,
    document         JSONB NOT NULL,
    access_mode      TEXT NOT NULL,
    source           TEXT NOT NULL,
    source_id        BIGINT,
    reason           TEXT NOT NULL DEFAULT '',
    actor_id         BIGINT REFERENCES app_users(id) ON DELETE SET NULL,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (organization_id, version)
);

-- ---------------------------------------------------------------------------
-- Self-serve billing (Razorpay)
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS billing_customers (
    id                    BIGSERIAL PRIMARY KEY,
    organization_id       BIGINT NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,
    provider              TEXT NOT NULL DEFAULT 'razorpay',
    mode                  TEXT NOT NULL CHECK (mode IN ('test', 'live')),
    provider_customer_id  TEXT,
    email                 TEXT,
    created_at            TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (organization_id, provider, mode)
);

CREATE TABLE IF NOT EXISTS billing_subscriptions (
    id                       BIGSERIAL PRIMARY KEY,
    subscription_uid         UUID NOT NULL DEFAULT gen_random_uuid(),
    organization_id          BIGINT NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,
    plan_version_id          BIGINT NOT NULL REFERENCES plan_versions(id),

    provider                 TEXT NOT NULL DEFAULT 'razorpay',
    mode                     TEXT NOT NULL CHECK (mode IN ('test', 'live')),
    provider_subscription_id TEXT,

    status                   TEXT NOT NULL DEFAULT 'draft' CHECK (status IN (
                                 'draft', 'pending_payment', 'active', 'renewal_due', 'past_due',
                                 'grace_period', 'suspended', 'cancelled', 'expired', 'terminated')),
    quantity                 INTEGER NOT NULL DEFAULT 1 CHECK (quantity >= 1),

    current_period_start     TIMESTAMPTZ,
    current_period_end       TIMESTAMPTZ,
    cancel_at_period_end     BOOLEAN NOT NULL DEFAULT false,
    grace_until              TIMESTAMPTZ,

    -- The provider timestamp of the newest event applied. A webhook older than
    -- this changes nothing, which is what makes out-of-order delivery safe.
    provider_event_at        TIMESTAMPTZ,

    created_by               BIGINT REFERENCES app_users(id) ON DELETE SET NULL,
    created_at               TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at               TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    cancelled_at             TIMESTAMPTZ,
    ended_at                 TIMESTAMPTZ
);

CREATE UNIQUE INDEX IF NOT EXISTS billing_subscriptions_uid_idx
    ON billing_subscriptions (subscription_uid);

-- One subscription per provider subscription id, per environment.
CREATE UNIQUE INDEX IF NOT EXISTS billing_subscriptions_provider_idx
    ON billing_subscriptions (provider, mode, provider_subscription_id)
    WHERE provider_subscription_id IS NOT NULL;

-- "One live subscription per organization" as a database fact, not a check in
-- application code that a concurrent request could race past.
CREATE UNIQUE INDEX IF NOT EXISTS billing_subscriptions_live_idx
    ON billing_subscriptions (organization_id)
    WHERE status IN ('draft', 'pending_payment', 'active', 'renewal_due', 'past_due', 'grace_period');

-- Every webhook ever received. The UNIQUE on the provider's event id is the
-- replay guard: a duplicate delivery inserts nothing and is answered 200.
CREATE TABLE IF NOT EXISTS billing_events (
    id                  BIGSERIAL PRIMARY KEY,
    provider            TEXT NOT NULL DEFAULT 'razorpay',
    mode                TEXT NOT NULL CHECK (mode IN ('test', 'live')),
    provider_event_id   TEXT NOT NULL,
    event_type          TEXT NOT NULL,
    payload             JSONB NOT NULL,
    signature_verified  BOOLEAN NOT NULL DEFAULT false,
    subscription_id     BIGINT REFERENCES billing_subscriptions(id) ON DELETE SET NULL,
    provider_event_at   TIMESTAMPTZ,
    received_at         TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    processed_at        TIMESTAMPTZ,
    -- applied | ignored_duplicate | ignored_stale | ignored_unknown |
    -- amount_mismatch | identity_mismatch | failed
    outcome             TEXT,
    UNIQUE (provider, mode, provider_event_id)
);

-- Anything received but not applied is an alert, not a backlog: the insert and
-- the apply share one transaction, so this should always be empty.
CREATE INDEX IF NOT EXISTS billing_events_unprocessed_idx
    ON billing_events (received_at) WHERE processed_at IS NULL;

CREATE TABLE IF NOT EXISTS billing_payments (
    id                   BIGSERIAL PRIMARY KEY,
    subscription_id      BIGINT REFERENCES billing_subscriptions(id) ON DELETE SET NULL,
    organization_id      BIGINT NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,
    provider             TEXT NOT NULL DEFAULT 'razorpay',
    mode                 TEXT NOT NULL CHECK (mode IN ('test', 'live')),
    provider_payment_id  TEXT,
    provider_invoice_id  TEXT,
    amount_paise         BIGINT NOT NULL DEFAULT 0,
    currency             TEXT NOT NULL DEFAULT 'INR',
    status               TEXT NOT NULL CHECK (status IN ('captured', 'failed', 'refunded', 'disputed')),
    paid_at              TIMESTAMPTZ,
    created_at           TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (provider, mode, provider_payment_id)
);

CREATE INDEX IF NOT EXISTS billing_payments_org_idx
    ON billing_payments (organization_id, created_at DESC);

-- ---------------------------------------------------------------------------
-- Enterprise contracts — negotiated, never self-serve
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS commercial_contracts (
    id                  BIGSERIAL PRIMARY KEY,
    contract_uid        UUID NOT NULL DEFAULT gen_random_uuid(),
    contract_ref        TEXT,
    -- NULL until the organization it belongs to has been provisioned.
    organization_id     BIGINT REFERENCES organizations(id) ON DELETE SET NULL,
    organization_name   TEXT NOT NULL,

    status              TEXT NOT NULL DEFAULT 'draft' CHECK (status IN (
                            'draft', 'quoted', 'contracted', 'pending_payment', 'active', 'renewal_due',
                            'past_due', 'grace_period', 'suspended', 'cancelled', 'expired', 'terminated')),

    plan_version_id     BIGINT REFERENCES plan_versions(id) ON DELETE SET NULL,
    seat_limit          INTEGER CHECK (seat_limit IS NULL OR seat_limit >= 0),
    storage_gb          INTEGER CHECK (storage_gb IS NULL OR storage_gb >= 0),
    enabled_features    TEXT[] NOT NULL DEFAULT '{}',
    enabled_allowances  TEXT[] NOT NULL DEFAULT '{}',
    limits              JSONB NOT NULL DEFAULT '{}'::jsonb,

    support_tier        TEXT NOT NULL DEFAULT 'standard',
    billing_frequency   TEXT NOT NULL DEFAULT 'annual'
                        CHECK (billing_frequency IN ('monthly', 'quarterly', 'annual', 'one_time', 'custom')),
    amount_paise        BIGINT NOT NULL DEFAULT 0,
    currency            TEXT NOT NULL DEFAULT 'INR',
    grace_days          INTEGER,
    start_date          DATE,
    end_date            DATE,
    custom_terms        TEXT NOT NULL DEFAULT '',

    created_by          BIGINT REFERENCES app_users(id) ON DELETE SET NULL,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE UNIQUE INDEX IF NOT EXISTS commercial_contracts_uid_idx
    ON commercial_contracts (contract_uid);
CREATE UNIQUE INDEX IF NOT EXISTS commercial_contracts_ref_idx
    ON commercial_contracts (contract_ref) WHERE contract_ref IS NOT NULL;

-- One live contract per organization.
CREATE UNIQUE INDEX IF NOT EXISTS commercial_contracts_live_idx
    ON commercial_contracts (organization_id)
    WHERE organization_id IS NOT NULL
      AND status IN ('contracted', 'pending_payment', 'active', 'renewal_due', 'past_due',
                     'grace_period', 'suspended');

CREATE TABLE IF NOT EXISTS contract_events (
    id           BIGSERIAL PRIMARY KEY,
    contract_id  BIGINT NOT NULL REFERENCES commercial_contracts(id) ON DELETE CASCADE,
    event        TEXT NOT NULL,
    previous     JSONB,
    new          JSONB,
    reason       TEXT NOT NULL DEFAULT '',
    actor_id     BIGINT REFERENCES app_users(id) ON DELETE SET NULL,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS contract_events_contract_idx
    ON contract_events (contract_id, created_at DESC);

-- An in-app "talk to us about Enterprise" request. No pricing is shown to
-- anyone for this: it exists so a firm can ask, and so staff can answer.
CREATE TABLE IF NOT EXISTS enterprise_enquiries (
    id                 BIGSERIAL PRIMARY KEY,
    enquiry_uid        UUID NOT NULL DEFAULT gen_random_uuid(),
    organization_name  TEXT NOT NULL,
    contact_name       TEXT NOT NULL DEFAULT '',
    email              TEXT NOT NULL,
    phone              TEXT NOT NULL DEFAULT '',
    seats_estimate     INTEGER,
    message            TEXT NOT NULL DEFAULT '',
    status             TEXT NOT NULL DEFAULT 'new'
                       CHECK (status IN ('new', 'contacted', 'quoted', 'won', 'lost', 'spam')),
    -- Who asked, when they were signed in. NULL for an anonymous enquiry.
    requested_by       BIGINT REFERENCES app_users(id) ON DELETE SET NULL,
    organization_id    BIGINT REFERENCES organizations(id) ON DELETE SET NULL,
    contract_id        BIGINT REFERENCES commercial_contracts(id) ON DELETE SET NULL,
    created_at         TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at         TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE UNIQUE INDEX IF NOT EXISTS enterprise_enquiries_uid_idx
    ON enterprise_enquiries (enquiry_uid);

-- ---------------------------------------------------------------------------
-- Provisioning — one run, many steps, resumable
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS provisioning_runs (
    id               BIGSERIAL PRIMARY KEY,
    run_uid          UUID NOT NULL DEFAULT gen_random_uuid(),
    kind             TEXT NOT NULL,
    -- The caller's stable key. A retry with the same key resumes this run
    -- instead of creating a second organization.
    idempotency_key  TEXT NOT NULL,
    status           TEXT NOT NULL DEFAULT 'pending'
                     CHECK (status IN ('pending', 'running', 'partial', 'succeeded', 'failed', 'cancelled')),
    -- A dry run plans every step and writes nothing else.
    dry_run          BOOLEAN NOT NULL DEFAULT false,

    organization_id  BIGINT REFERENCES organizations(id) ON DELETE SET NULL,
    contract_id      BIGINT REFERENCES commercial_contracts(id) ON DELETE SET NULL,
    requested_by     BIGINT REFERENCES app_users(id) ON DELETE SET NULL,

    input            JSONB NOT NULL DEFAULT '{}'::jsonb,
    result           JSONB NOT NULL DEFAULT '{}'::jsonb,
    error            TEXT,
    started_at       TIMESTAMPTZ,
    finished_at      TIMESTAMPTZ,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE UNIQUE INDEX IF NOT EXISTS provisioning_runs_uid_idx
    ON provisioning_runs (run_uid);

-- The idempotency guarantee. Dry runs are excluded: planning the same thing
-- twice is free and must not collide with the real run's key.
CREATE UNIQUE INDEX IF NOT EXISTS provisioning_runs_key_idx
    ON provisioning_runs (kind, idempotency_key) WHERE dry_run = false;

CREATE INDEX IF NOT EXISTS provisioning_runs_recent_idx
    ON provisioning_runs (created_at DESC);

-- One row per step, so a failure is recoverable at step granularity: earlier
-- steps stay committed and `resume` re-runs only what is pending or failed.
CREATE TABLE IF NOT EXISTS provisioning_steps (
    id           BIGSERIAL PRIMARY KEY,
    run_id       BIGINT NOT NULL REFERENCES provisioning_runs(id) ON DELETE CASCADE,
    step         TEXT NOT NULL,
    position     INTEGER NOT NULL,
    status       TEXT NOT NULL DEFAULT 'pending'
                 CHECK (status IN ('pending', 'running', 'succeeded', 'failed', 'skipped')),
    attempts     INTEGER NOT NULL DEFAULT 0,
    result       JSONB NOT NULL DEFAULT '{}'::jsonb,
    error        TEXT,
    started_at   TIMESTAMPTZ,
    finished_at  TIMESTAMPTZ,
    UNIQUE (run_id, step)
);

CREATE INDEX IF NOT EXISTS provisioning_steps_run_idx
    ON provisioning_steps (run_id, position);

-- One row per item of a bulk operation, so one bad item never rolls back the
-- rest and the caller gets a per-item answer.
CREATE TABLE IF NOT EXISTS provisioning_items (
    id          BIGSERIAL PRIMARY KEY,
    run_id      BIGINT NOT NULL REFERENCES provisioning_runs(id) ON DELETE CASCADE,
    item_key    TEXT NOT NULL,
    position    INTEGER NOT NULL DEFAULT 0,
    status      TEXT NOT NULL DEFAULT 'pending'
                CHECK (status IN ('pending', 'succeeded', 'failed', 'skipped')),
    error_code  TEXT,
    error       TEXT,
    result      JSONB NOT NULL DEFAULT '{}'::jsonb,
    input       JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (run_id, item_key)
);

CREATE INDEX IF NOT EXISTS provisioning_items_run_idx
    ON provisioning_items (run_id, position);
