-- ---------------------------------------------------------------------------
-- What kind of organization this is, beside the one the engine reads.
--
-- Apply with the other files in this folder. Re-runnable.
--
-- Depends on: nothing. Safe to apply before or after platform_governance.sql.
-- ---------------------------------------------------------------------------
--
-- WHY THIS IS NOT A COLUMN ON `organizations`.
--
-- The specifications ask for law firms, corporate organizations, CA firms and
-- educational institutions as organization *types*, and the obvious move is to
-- widen `organizations.org_type`. That column must not be touched.
--
-- `org_type` is `individual | firm | platform`, and it is **structural, not
-- descriptive**: `individual` means a single person's Personal workspace with
-- exactly one owner, `platform` is the Madhav.ai context nobody may work
-- inside, and `schema/authorization.sql` has a trigger that branches on both
-- plus a unique index guaranteeing one platform row. Adding `law_firm` to that
-- CHECK would put a value through code that asks "is this a firm?" and gets
-- the wrong answer.
--
-- A law firm and a CA firm are both structurally a `firm`. What differs is the
-- profession, which is a different axis and belongs in its own table. Keeping
-- them apart is what lets the Command Center classify an organization without
-- any risk of changing who can see what.

CREATE TABLE IF NOT EXISTS organization_profiles (
    organization_id  BIGINT PRIMARY KEY REFERENCES organizations(id) ON DELETE CASCADE,

    -- The professional ecosystem. 'legal' and 'education' are real today;
    -- 'corporate' and 'ca' are recorded so an organization can be classified
    -- before the customer-facing modules exist, and the capability registry is
    -- what stops that classification implying the features work.
    sector           TEXT CHECK (sector IN ('legal', 'corporate', 'ca', 'education', 'other')),

    -- Within a sector: 'law_firm', 'chambers', 'in_house', 'ca_firm',
    -- 'university', 'college', 'coaching'. Free text under a sector rather
    -- than a second CHECK, because the list differs per profession and will
    -- grow; the Command Center offers a known set and stores what it offered.
    subtype          TEXT,

    -- The registered name, where it differs from the display name people use.
    legal_name       TEXT,
    -- A registration reference (CIN, LLPIN, firm registration number, AISHE
    -- code). Recorded as given; nothing here validates it, and nothing should
    -- pretend to.
    registration_ref TEXT,

    -- Where the organization is, for jurisdiction and for tax treatment. Both
    -- optional: an organization may be administered long before anyone asks.
    state_code       TEXT,
    country_code     TEXT NOT NULL DEFAULT 'IN',

    notes            TEXT,
    updated_by       BIGINT REFERENCES app_users(id) ON DELETE SET NULL,
    updated_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    created_at       TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS organization_profiles_sector_idx
    ON organization_profiles (sector) WHERE sector IS NOT NULL;

-- ---------------------------------------------------------------------------
-- Verified domains
-- ---------------------------------------------------------------------------
-- An organization may claim an email domain. Claiming is not verifying, and
-- the two are separate columns on purpose: a verified domain is evidence, and
-- an unverified one is an assertion. Nothing in this repository auto-joins a
-- user to an organization by their email domain, and this table does not
-- change that — it records the claim, and the Command Center shows whether it
-- was ever proved.
CREATE TABLE IF NOT EXISTS organization_domains (
    id               BIGSERIAL PRIMARY KEY,
    organization_id  BIGINT NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,
    domain           TEXT NOT NULL,

    verified_at      TIMESTAMPTZ,
    verified_by      BIGINT REFERENCES app_users(id) ON DELETE SET NULL,
    -- How it was proved: a DNS record, a reply from an address at the domain,
    -- or a member of staff confirming it out of band. Recorded so a later
    -- reader can judge how much the verification is worth.
    verified_method  TEXT CHECK (verified_method IN ('dns', 'email', 'manual')),

    added_by         BIGINT REFERENCES app_users(id) ON DELETE SET NULL,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),

    -- A verification has a time and a method, or it has neither.
    CONSTRAINT domain_verification_complete
        CHECK ((verified_at IS NULL) = (verified_method IS NULL))
);
-- One claim per domain per organization. Deliberately *not* globally unique:
-- two organizations may both claim the same domain, and which one is right is
-- a question for a human, not a constraint violation at insert time.
CREATE UNIQUE INDEX IF NOT EXISTS organization_domains_pair_idx
    ON organization_domains (organization_id, lower(domain));
CREATE INDEX IF NOT EXISTS organization_domains_domain_idx
    ON organization_domains (lower(domain));

-- ---------------------------------------------------------------------------
-- Departments and teams
-- ---------------------------------------------------------------------------
-- A practice group in a law firm, a business unit in a corporate legal
-- department, an audit team in a CA firm, a faculty or a cohort in an
-- institution.
--
-- `teams` already exists in schema/authorization.sql and is load-bearing for
-- authorization: a team grants access. A department is organizational rather
-- than permissive — "which part of the firm is this" — so it is a separate
-- table and grants nothing. A department may point at a team when the two
-- happen to coincide.
CREATE TABLE IF NOT EXISTS organization_departments (
    id               BIGSERIAL PRIMARY KEY,
    department_uid   UUID NOT NULL DEFAULT gen_random_uuid(),
    organization_id  BIGINT NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,
    parent_id        BIGINT REFERENCES organization_departments(id) ON DELETE SET NULL,

    name             TEXT NOT NULL,
    kind             TEXT CHECK (kind IN ('practice_group', 'business_unit', 'audit_team',
                                          'faculty', 'cohort', 'other')),
    -- The team whose members this department corresponds to, when one exists.
    -- Access still comes from the team; this is a label on top of it.
    team_id          BIGINT REFERENCES teams(id) ON DELETE SET NULL,
    head_user_id     BIGINT REFERENCES app_users(id) ON DELETE SET NULL,

    status           TEXT NOT NULL DEFAULT 'active'
                     CHECK (status IN ('active', 'archived')),
    created_by       BIGINT REFERENCES app_users(id) ON DELETE SET NULL,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),

    -- A department cannot be its own parent. Deeper cycles are not reachable
    -- through the Command Center, which only ever sets a parent that already
    -- exists above it; a CHECK cannot see further than this row.
    CONSTRAINT department_not_own_parent CHECK (parent_id IS NULL OR parent_id <> id)
);
CREATE UNIQUE INDEX IF NOT EXISTS organization_departments_uid_idx
    ON organization_departments (department_uid);
CREATE UNIQUE INDEX IF NOT EXISTS organization_departments_name_idx
    ON organization_departments (organization_id, lower(name))
    WHERE status = 'active';
CREATE INDEX IF NOT EXISTS organization_departments_org_idx
    ON organization_departments (organization_id, status);
