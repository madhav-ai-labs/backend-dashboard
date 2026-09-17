-- Madhav.ai authorization foundation.
--
-- One authorization model for every context. A context is an `organizations`
-- row: org_type 'individual' is a user's Personal workspace (exactly one owner),
-- 'firm' is an organization with many members, 'platform' is Madhav.ai acting
-- for itself (background prefetch, healing) and has no members at all.
--
-- Ownership, membership, assignment and permission are four different
-- relationships and live in four different places:
--
--   ownership     the context a resource belongs to (organization_id on it)
--   membership    organization_members
--   assignment    matter_assignments
--   permission    authz_profiles + authz_grants, narrowed by ethical_walls,
--                 classification, org_policies and time
--
-- Idempotent: safe to run repeatedly. Nothing here moves or deletes data; the
-- backfill that fills new columns for existing rows is scripts/authz_backfill.py.

-- ---------------------------------------------------------------------------
-- Contexts
-- ---------------------------------------------------------------------------
ALTER TABLE organizations ADD COLUMN IF NOT EXISTS owner_user_id BIGINT REFERENCES app_users(id) ON DELETE SET NULL;

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'organizations_org_type_check') THEN
        ALTER TABLE organizations ADD CONSTRAINT organizations_org_type_check
            CHECK (org_type IN ('individual', 'firm', 'platform')) NOT VALID;
    END IF;
END $$;

-- A user has at most one Personal context.
CREATE UNIQUE INDEX IF NOT EXISTS uq_organizations_personal_owner
    ON organizations (owner_user_id) WHERE org_type = 'individual' AND owner_user_id IS NOT NULL;
-- There is exactly one platform context.
CREATE UNIQUE INDEX IF NOT EXISTS uq_organizations_platform ON organizations ((org_type)) WHERE org_type = 'platform';

-- ---------------------------------------------------------------------------
-- Platform staff — the Madhav.ai team. Global corpus review, platform settings.
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS platform_staff (
    user_id     BIGINT PRIMARY KEY REFERENCES app_users(id) ON DELETE CASCADE,
    role        TEXT NOT NULL DEFAULT 'staff' CHECK (role IN ('staff', 'admin')),
    granted_by  BIGINT REFERENCES app_users(id) ON DELETE SET NULL,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS platform_settings (
    key         TEXT PRIMARY KEY,
    value       JSONB NOT NULL,
    updated_by  BIGINT REFERENCES app_users(id) ON DELETE SET NULL,
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
INSERT INTO platform_settings (key, value) VALUES
    ('external_share.default_days', '7'::jsonb),
    ('external_share.max_days', '30'::jsonb),
    ('external_share.allowed_resource_types', '["artifact", "document"]'::jsonb)
ON CONFLICT (key) DO NOTHING;

-- ---------------------------------------------------------------------------
-- Roles and permission profiles (organization-scoped)
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS authz_profiles (
    id               BIGSERIAL PRIMARY KEY,
    profile_uid      UUID NOT NULL DEFAULT gen_random_uuid() UNIQUE,
    organization_id  BIGINT NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,
    key              TEXT NOT NULL,
    name             TEXT NOT NULL,
    description      TEXT,
    -- {"matter_scope": "assigned|all|none", "clearance": "<tier>",
    --  "features": {"<feature>": ["<verb>", ...]}, "capabilities": ["member.manage", ...]}
    rules            JSONB NOT NULL,
    version          INTEGER NOT NULL DEFAULT 1,
    is_system        BOOLEAN NOT NULL DEFAULT FALSE,
    archived_at      TIMESTAMPTZ,
    created_by       BIGINT REFERENCES app_users(id) ON DELETE SET NULL,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (organization_id, key),
    UNIQUE (organization_id, id)
);

-- Every published version of every profile, immutable: "what could this person
-- do when this happened?" stays answerable after the profile changes.
CREATE TABLE IF NOT EXISTS authz_profile_versions (
    id               BIGSERIAL PRIMARY KEY,
    profile_id       BIGINT NOT NULL REFERENCES authz_profiles(id) ON DELETE CASCADE,
    organization_id  BIGINT NOT NULL,
    version          INTEGER NOT NULL,
    rules            JSONB NOT NULL,
    changed_by       BIGINT REFERENCES app_users(id) ON DELETE SET NULL,
    reason           TEXT,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (profile_id, version)
);

CREATE TABLE IF NOT EXISTS authz_roles (
    id               BIGSERIAL PRIMARY KEY,
    role_uid         UUID NOT NULL DEFAULT gen_random_uuid() UNIQUE,
    organization_id  BIGINT NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,
    key              TEXT NOT NULL,
    name             TEXT NOT NULL,
    description      TEXT,
    profile_id       BIGINT NOT NULL,
    is_system        BOOLEAN NOT NULL DEFAULT FALSE,
    archived_at      TIMESTAMPTZ,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (organization_id, key),
    UNIQUE (organization_id, id),
    -- A role can only point at a profile of its own organization.
    FOREIGN KEY (organization_id, profile_id) REFERENCES authz_profiles (organization_id, id)
);

-- ---------------------------------------------------------------------------
-- Memberships
-- ---------------------------------------------------------------------------
ALTER TABLE organization_members ADD COLUMN IF NOT EXISTS membership_uid UUID NOT NULL DEFAULT gen_random_uuid();
ALTER TABLE organization_members ADD COLUMN IF NOT EXISTS role_id BIGINT;
ALTER TABLE organization_members ADD COLUMN IF NOT EXISTS profile_id BIGINT;
ALTER TABLE organization_members ADD COLUMN IF NOT EXISTS title TEXT;
ALTER TABLE organization_members ADD COLUMN IF NOT EXISTS seat_status TEXT NOT NULL DEFAULT 'active';
ALTER TABLE organization_members ADD COLUMN IF NOT EXISTS starts_at TIMESTAMPTZ;
ALTER TABLE organization_members ADD COLUMN IF NOT EXISTS ends_at TIMESTAMPTZ;
ALTER TABLE organization_members ADD COLUMN IF NOT EXISTS removed_at TIMESTAMPTZ;
ALTER TABLE organization_members ADD COLUMN IF NOT EXISTS removed_by BIGINT REFERENCES app_users(id) ON DELETE SET NULL;
CREATE UNIQUE INDEX IF NOT EXISTS uq_organization_members_uid ON organization_members (membership_uid);
CREATE INDEX IF NOT EXISTS idx_organization_members_user ON organization_members (user_id, status);

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'organization_members_status_check') THEN
        ALTER TABLE organization_members ADD CONSTRAINT organization_members_status_check
            CHECK (status IN ('invited', 'active', 'suspended', 'removed', 'departed')) NOT VALID;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'organization_members_seat_check') THEN
        ALTER TABLE organization_members ADD CONSTRAINT organization_members_seat_check
            CHECK (seat_status IN ('active', 'inactive')) NOT VALID;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'organization_members_role_fk') THEN
        ALTER TABLE organization_members ADD CONSTRAINT organization_members_role_fk
            FOREIGN KEY (organization_id, role_id) REFERENCES authz_roles (organization_id, id);
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'organization_members_profile_fk') THEN
        ALTER TABLE organization_members ADD CONSTRAINT organization_members_profile_fk
            FOREIGN KEY (organization_id, profile_id) REFERENCES authz_profiles (organization_id, id);
    END IF;
END $$;

-- A Personal context has one member, and that member is its owner. A platform
-- context has none.
CREATE OR REPLACE FUNCTION fn_membership_context_rules()
RETURNS trigger
LANGUAGE plpgsql
AS $fn$
DECLARE
    ctx RECORD;
BEGIN
    SELECT org_type, owner_user_id INTO ctx FROM organizations WHERE id = NEW.organization_id;
    IF ctx.org_type = 'platform' THEN
        RAISE EXCEPTION 'the platform context has no members' USING ERRCODE = 'check_violation';
    END IF;
    IF ctx.org_type = 'individual' THEN
        IF ctx.owner_user_id IS NOT NULL AND ctx.owner_user_id <> NEW.user_id THEN
            RAISE EXCEPTION 'a personal context has exactly one member, its owner'
                USING ERRCODE = 'check_violation';
        END IF;
        IF EXISTS (SELECT 1 FROM organization_members
                   WHERE organization_id = NEW.organization_id AND user_id <> NEW.user_id) THEN
            RAISE EXCEPTION 'a personal context has exactly one member, its owner'
                USING ERRCODE = 'check_violation';
        END IF;
    END IF;
    RETURN NEW;
END;
$fn$;

DROP TRIGGER IF EXISTS trg_membership_context_rules ON organization_members;
CREATE TRIGGER trg_membership_context_rules
    BEFORE INSERT OR UPDATE OF organization_id, user_id ON organization_members
    FOR EACH ROW EXECUTE FUNCTION fn_membership_context_rules();

-- ---------------------------------------------------------------------------
-- Teams
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS teams (
    id               BIGSERIAL PRIMARY KEY,
    team_uid         UUID NOT NULL DEFAULT gen_random_uuid() UNIQUE,
    organization_id  BIGINT NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,
    name             TEXT NOT NULL,
    description      TEXT,
    kind             TEXT NOT NULL DEFAULT 'team' CHECK (kind IN ('team', 'practice_group')),
    lead_user_id     BIGINT REFERENCES app_users(id) ON DELETE SET NULL,
    archived_at      TIMESTAMPTZ,
    created_by       BIGINT REFERENCES app_users(id) ON DELETE SET NULL,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (organization_id, id)
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_teams_name ON teams (organization_id, lower(name)) WHERE archived_at IS NULL;

CREATE TABLE IF NOT EXISTS team_members (
    team_id          BIGINT NOT NULL REFERENCES teams(id) ON DELETE CASCADE,
    user_id          BIGINT NOT NULL REFERENCES app_users(id) ON DELETE CASCADE,
    organization_id  BIGINT NOT NULL,
    added_by         BIGINT REFERENCES app_users(id) ON DELETE SET NULL,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (team_id, user_id),
    FOREIGN KEY (organization_id, team_id) REFERENCES teams (organization_id, id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_team_members_user ON team_members (organization_id, user_id);

-- ---------------------------------------------------------------------------
-- Classification and features on existing resources
-- ---------------------------------------------------------------------------
DO $$
DECLARE
    t TEXT;
BEGIN
    FOREACH t IN ARRAY ARRAY['workspace_matters', 'workspace_documents', 'workspace_artifacts',
                             'workspace_sessions', 'workspace_events'] LOOP
        EXECUTE format('ALTER TABLE %I ADD COLUMN IF NOT EXISTS classification TEXT NOT NULL DEFAULT ''internal''', t);
        IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = t || '_classification_check') THEN
            EXECUTE format(
                'ALTER TABLE %I ADD CONSTRAINT %I CHECK (classification IN '
                '(''client_shareable'', ''internal'', ''confidential'', ''privileged'', ''highly_restricted''))',
                t, t || '_classification_check');
        END IF;
    END LOOP;
END $$;

ALTER TABLE workspace_documents ADD COLUMN IF NOT EXISTS feature TEXT NOT NULL DEFAULT 'documents';
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'workspace_documents_feature_check') THEN
        ALTER TABLE workspace_documents ADD CONSTRAINT workspace_documents_feature_check
            CHECK (feature IN ('documents', 'evidence', 'strategy'));
    END IF;
END $$;

-- Draft workflow state (the review → approve → finalize engine is layered on
-- this later; authorization already reads it: a finalized draft is not editable).
ALTER TABLE workspace_artifacts ADD COLUMN IF NOT EXISTS workflow_state TEXT NOT NULL DEFAULT 'draft';
ALTER TABLE workspace_artifacts ADD COLUMN IF NOT EXISTS finalized_at TIMESTAMPTZ;
ALTER TABLE workspace_artifacts ADD COLUMN IF NOT EXISTS finalized_by BIGINT;
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'workspace_artifacts_workflow_check') THEN
        ALTER TABLE workspace_artifacts ADD CONSTRAINT workspace_artifacts_workflow_check
            CHECK (workflow_state IN ('draft', 'in_review', 'changes_requested', 'approved', 'finalized'));
    END IF;
END $$;

-- ---------------------------------------------------------------------------
-- Matter assignments
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS matter_assignments (
    id               BIGSERIAL PRIMARY KEY,
    assignment_uid   UUID NOT NULL DEFAULT gen_random_uuid() UNIQUE,
    organization_id  BIGINT NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,
    matter_id        BIGINT NOT NULL REFERENCES workspace_matters(id) ON DELETE CASCADE,
    subject_type     TEXT NOT NULL CHECK (subject_type IN ('user', 'team')),
    subject_id       BIGINT NOT NULL,
    assignment_role  TEXT NOT NULL CHECK (assignment_role IN
                        ('responsible', 'co_counsel', 'reviewer', 'researcher', 'drafter', 'observer')),
    profile_id       BIGINT,
    -- {"features": ["drafting", ...]} narrows what the assignment covers; NULL = the whole matter.
    scope            JSONB,
    status           TEXT NOT NULL DEFAULT 'active' CHECK (status IN
                        ('proposed', 'active', 'suspended', 'completed', 'reassigned')),
    starts_at        TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    ends_at          TIMESTAMPTZ,
    reason           TEXT,
    created_by       BIGINT REFERENCES app_users(id) ON DELETE SET NULL,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    ended_at         TIMESTAMPTZ,
    ended_by         BIGINT REFERENCES app_users(id) ON DELETE SET NULL,
    FOREIGN KEY (organization_id, profile_id) REFERENCES authz_profiles (organization_id, id)
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_matter_assignments_active
    ON matter_assignments (matter_id, subject_type, subject_id) WHERE status IN ('proposed', 'active', 'suspended');
CREATE INDEX IF NOT EXISTS idx_matter_assignments_subject
    ON matter_assignments (organization_id, subject_type, subject_id, status);

-- ---------------------------------------------------------------------------
-- Grants and explicit denies
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS authz_grants (
    id               BIGSERIAL PRIMARY KEY,
    grant_uid        UUID NOT NULL DEFAULT gen_random_uuid() UNIQUE,
    organization_id  BIGINT NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,
    subject_type     TEXT NOT NULL CHECK (subject_type IN ('user', 'team', 'role', 'external')),
    subject_id       BIGINT NOT NULL,
    scope_type       TEXT NOT NULL CHECK (scope_type IN ('organization', 'matter', 'feature', 'resource')),
    matter_id        BIGINT REFERENCES workspace_matters(id) ON DELETE CASCADE,
    feature          TEXT,
    resource_type    TEXT,
    resource_id      BIGINT,
    -- Verbs ('view', 'edit', ...) or '*'.
    verbs            TEXT[] NOT NULL,
    effect           TEXT NOT NULL CHECK (effect IN ('allow', 'deny')),
    -- An allow may raise clearance inside its own scope.
    clearance        TEXT CHECK (clearance IN
                        ('client_shareable', 'internal', 'confidential', 'privileged', 'highly_restricted')),
    source           TEXT NOT NULL DEFAULT 'direct' CHECK (source IN ('direct', 'override', 'share')),
    starts_at        TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    expires_at       TIMESTAMPTZ,
    reason           TEXT,
    created_by       BIGINT REFERENCES app_users(id) ON DELETE SET NULL,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    revoked_at       TIMESTAMPTZ,
    revoked_by       BIGINT REFERENCES app_users(id) ON DELETE SET NULL,
    CHECK ((scope_type = 'organization' AND matter_id IS NULL AND resource_id IS NULL)
        OR (scope_type = 'matter' AND matter_id IS NOT NULL AND resource_id IS NULL)
        OR (scope_type = 'feature' AND feature IS NOT NULL AND resource_id IS NULL)
        OR (scope_type = 'resource' AND resource_type IS NOT NULL AND resource_id IS NOT NULL))
);
CREATE INDEX IF NOT EXISTS idx_authz_grants_subject
    ON authz_grants (organization_id, subject_type, subject_id) WHERE revoked_at IS NULL;
CREATE INDEX IF NOT EXISTS idx_authz_grants_resource
    ON authz_grants (organization_id, resource_type, resource_id) WHERE revoked_at IS NULL;

-- ---------------------------------------------------------------------------
-- Ethical walls: the listed people are walled OUT of the scope.
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS ethical_walls (
    id               BIGSERIAL PRIMARY KEY,
    wall_uid         UUID NOT NULL DEFAULT gen_random_uuid() UNIQUE,
    organization_id  BIGINT NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,
    scope_type       TEXT NOT NULL CHECK (scope_type IN ('matter', 'resource')),
    matter_id        BIGINT REFERENCES workspace_matters(id) ON DELETE CASCADE,
    resource_type    TEXT,
    resource_id      BIGINT,
    title            TEXT NOT NULL,
    reason           TEXT,
    status           TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'removed')),
    created_by       BIGINT REFERENCES app_users(id) ON DELETE SET NULL,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    removed_by       BIGINT REFERENCES app_users(id) ON DELETE SET NULL,
    removed_at       TIMESTAMPTZ,
    CHECK ((scope_type = 'matter' AND matter_id IS NOT NULL)
        OR (scope_type = 'resource' AND resource_type IS NOT NULL AND resource_id IS NOT NULL)),
    UNIQUE (organization_id, id)
);

CREATE TABLE IF NOT EXISTS ethical_wall_members (
    wall_id          BIGINT NOT NULL REFERENCES ethical_walls(id) ON DELETE CASCADE,
    organization_id  BIGINT NOT NULL,
    subject_type     TEXT NOT NULL CHECK (subject_type IN ('user', 'team')),
    subject_id       BIGINT NOT NULL,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (wall_id, subject_type, subject_id),
    FOREIGN KEY (organization_id, wall_id) REFERENCES ethical_walls (organization_id, id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_wall_members_subject ON ethical_wall_members (organization_id, subject_type, subject_id);

-- ---------------------------------------------------------------------------
-- Organization policies (versioned; exactly one active)
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS org_policies (
    id               BIGSERIAL PRIMARY KEY,
    organization_id  BIGINT NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,
    version          INTEGER NOT NULL,
    status           TEXT NOT NULL CHECK (status IN ('draft', 'active', 'superseded')),
    settings         JSONB NOT NULL,
    effective_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    created_by       BIGINT REFERENCES app_users(id) ON DELETE SET NULL,
    reason           TEXT,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (organization_id, version)
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_org_policies_active ON org_policies (organization_id) WHERE status = 'active';

-- ---------------------------------------------------------------------------
-- Invitations
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS org_invitations (
    id               BIGSERIAL PRIMARY KEY,
    invitation_uid   UUID NOT NULL DEFAULT gen_random_uuid() UNIQUE,
    organization_id  BIGINT NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,
    email            TEXT NOT NULL,
    token_hash       TEXT NOT NULL UNIQUE,
    role_id          BIGINT NOT NULL,
    team_ids         BIGINT[] NOT NULL DEFAULT '{}',
    title            TEXT,
    status           TEXT NOT NULL DEFAULT 'pending' CHECK (status IN
                        ('pending', 'accepted', 'rejected', 'revoked', 'expired')),
    expires_at       TIMESTAMPTZ NOT NULL,
    created_by       BIGINT REFERENCES app_users(id) ON DELETE SET NULL,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    responded_by     BIGINT REFERENCES app_users(id) ON DELETE SET NULL,
    responded_at     TIMESTAMPTZ,
    FOREIGN KEY (organization_id, role_id) REFERENCES authz_roles (organization_id, id)
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_org_invitations_pending
    ON org_invitations (organization_id, lower(email)) WHERE status = 'pending';

-- ---------------------------------------------------------------------------
-- External sharing (a resource, never a workspace)
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS external_identities (
    id                BIGSERIAL PRIMARY KEY,
    identity_uid      UUID NOT NULL DEFAULT gen_random_uuid() UNIQUE,
    email_normalized  TEXT NOT NULL UNIQUE,
    verified_at       TIMESTAMPTZ,
    -- One trial window per identity, ever. Set at the first verified access.
    trial_started_at  TIMESTAMPTZ,
    trial_ends_at     TIMESTAMPTZ,
    status            TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'blocked')),
    created_at        TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS resource_shares (
    id                    BIGSERIAL PRIMARY KEY,
    share_uid             UUID NOT NULL DEFAULT gen_random_uuid() UNIQUE,
    organization_id       BIGINT NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,
    resource_type         TEXT NOT NULL CHECK (resource_type IN ('artifact', 'document')),
    resource_id           BIGINT NOT NULL,
    recipient_type        TEXT NOT NULL DEFAULT 'external' CHECK (recipient_type IN ('external')),
    recipient_email       TEXT NOT NULL,
    external_identity_id  BIGINT NOT NULL REFERENCES external_identities(id) ON DELETE CASCADE,
    verbs                 TEXT[] NOT NULL,
    token_hash            TEXT NOT NULL UNIQUE,
    status                TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'revoked')),
    -- The share's own ceiling. Access also ends with the identity's trial window.
    expires_at            TIMESTAMPTZ NOT NULL,
    duration_days         NUMERIC(6, 2) NOT NULL,
    policy_version        INTEGER,
    message               TEXT,
    created_by            BIGINT REFERENCES app_users(id) ON DELETE SET NULL,
    created_at            TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    revoked_at            TIMESTAMPTZ,
    revoked_by            BIGINT REFERENCES app_users(id) ON DELETE SET NULL,
    revoke_reason         TEXT,
    CHECK (verbs <@ ARRAY['view', 'comment', 'download']::text[])
);
CREATE INDEX IF NOT EXISTS idx_resource_shares_resource ON resource_shares (organization_id, resource_type, resource_id);
CREATE INDEX IF NOT EXISTS idx_resource_shares_identity ON resource_shares (external_identity_id, status);

CREATE TABLE IF NOT EXISTS external_verifications (
    id                    BIGSERIAL PRIMARY KEY,
    external_identity_id  BIGINT NOT NULL REFERENCES external_identities(id) ON DELETE CASCADE,
    share_id              BIGINT NOT NULL REFERENCES resource_shares(id) ON DELETE CASCADE,
    code_hash             TEXT NOT NULL,
    attempts              INTEGER NOT NULL DEFAULT 0,
    expires_at            TIMESTAMPTZ NOT NULL,
    consumed_at           TIMESTAMPTZ,
    created_at            TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_external_verifications_identity ON external_verifications (external_identity_id, created_at DESC);

CREATE TABLE IF NOT EXISTS external_sessions (
    id                    BIGSERIAL PRIMARY KEY,
    session_uid           UUID NOT NULL DEFAULT gen_random_uuid() UNIQUE,
    external_identity_id  BIGINT NOT NULL REFERENCES external_identities(id) ON DELETE CASCADE,
    token_hash            TEXT NOT NULL UNIQUE,
    expires_at            TIMESTAMPTZ NOT NULL,
    revoked_at            TIMESTAMPTZ,
    user_agent            TEXT,
    ip_address            TEXT,
    created_at            TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    last_seen_at          TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- Comments on a resource, by a member or by an external recipient.
CREATE TABLE IF NOT EXISTS resource_comments (
    id                    BIGSERIAL PRIMARY KEY,
    comment_uid           UUID NOT NULL DEFAULT gen_random_uuid() UNIQUE,
    organization_id       BIGINT NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,
    resource_type         TEXT NOT NULL,
    resource_id           BIGINT NOT NULL,
    author_user_id        BIGINT REFERENCES app_users(id) ON DELETE SET NULL,
    -- An identity is only ever deleted when its data is erased; its comments go with it.
    author_identity_id    BIGINT REFERENCES external_identities(id) ON DELETE CASCADE,
    share_id              BIGINT REFERENCES resource_shares(id) ON DELETE SET NULL,
    body                  TEXT NOT NULL CHECK (length(body) BETWEEN 1 AND 5000),
    deleted_at            TIMESTAMPTZ,
    created_at            TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CHECK (author_user_id IS NOT NULL OR author_identity_id IS NOT NULL)
);
CREATE INDEX IF NOT EXISTS idx_resource_comments_resource ON resource_comments (organization_id, resource_type, resource_id);
DO $$
DECLARE
    fk TEXT;
BEGIN
    SELECT conname INTO fk FROM pg_constraint
    WHERE conrelid = 'resource_comments'::regclass AND contype = 'f'
      AND confrelid = 'external_identities'::regclass AND confdeltype <> 'c';
    IF fk IS NOT NULL THEN
        EXECUTE format('ALTER TABLE resource_comments DROP CONSTRAINT %I', fk);
        ALTER TABLE resource_comments ADD CONSTRAINT resource_comments_author_identity_fkey
            FOREIGN KEY (author_identity_id) REFERENCES external_identities(id) ON DELETE CASCADE;
    END IF;
END $$;

-- ---------------------------------------------------------------------------
-- Outbound messages: invitations and verification codes. A mailer delivers
-- them when SMTP is configured; until then they wait here, undelivered.
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS outbound_messages (
    id               BIGSERIAL PRIMARY KEY,
    message_uid      UUID NOT NULL DEFAULT gen_random_uuid() UNIQUE,
    organization_id  BIGINT REFERENCES organizations(id) ON DELETE SET NULL,
    channel          TEXT NOT NULL DEFAULT 'email' CHECK (channel IN ('email')),
    recipient        TEXT NOT NULL,
    kind             TEXT NOT NULL,
    subject          TEXT NOT NULL,
    body             TEXT NOT NULL,
    status           TEXT NOT NULL DEFAULT 'queued' CHECK (status IN ('queued', 'sent', 'failed')),
    attempts         INTEGER NOT NULL DEFAULT 0,
    last_error       TEXT,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    sent_at          TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS idx_outbound_messages_queue ON outbound_messages (status, created_at);

-- ---------------------------------------------------------------------------
-- Authorization versions: bumped in the same transaction as every security
-- change, read on every request, so a revocation takes effect on the next one.
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS authz_versions (
    scope       TEXT PRIMARY KEY,
    version     BIGINT NOT NULL DEFAULT 1,
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- ---------------------------------------------------------------------------
-- Audit: structured authorization fields. Nullable and additive; the hash
-- covers a field only when it is set, so existing chains still verify.
-- ---------------------------------------------------------------------------
ALTER TABLE audit_events ADD COLUMN IF NOT EXISTS actor_type TEXT;
ALTER TABLE audit_events ADD COLUMN IF NOT EXISTS matter_id BIGINT;
ALTER TABLE audit_events ADD COLUMN IF NOT EXISTS feature TEXT;
ALTER TABLE audit_events ADD COLUMN IF NOT EXISTS action TEXT;
ALTER TABLE audit_events ADD COLUMN IF NOT EXISTS decision TEXT;
ALTER TABLE audit_events ADD COLUMN IF NOT EXISTS reason_code TEXT;
ALTER TABLE audit_events ADD COLUMN IF NOT EXISTS permission_source TEXT;
ALTER TABLE audit_events ADD COLUMN IF NOT EXISTS target_user_id BIGINT;
ALTER TABLE audit_events ADD COLUMN IF NOT EXISTS previous_state JSONB;
ALTER TABLE audit_events ADD COLUMN IF NOT EXISTS new_state JSONB;
ALTER TABLE audit_events ADD COLUMN IF NOT EXISTS session_uid TEXT;
ALTER TABLE audit_events ADD COLUMN IF NOT EXISTS policy_version INTEGER;
ALTER TABLE audit_events ADD COLUMN IF NOT EXISTS correlation_id TEXT;
CREATE INDEX IF NOT EXISTS idx_audit_events_action ON audit_events (organization_id, action, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_audit_events_target ON audit_events (organization_id, target_user_id);
CREATE INDEX IF NOT EXISTS idx_audit_events_actor ON audit_events (organization_id, actor_id, id DESC);

-- ---------------------------------------------------------------------------
-- Tenant integrity: a row may only point at a matter, session or document of
-- its own organization. Defense in depth behind the application's resolvers.
-- ---------------------------------------------------------------------------
CREATE OR REPLACE FUNCTION fn_assert_same_org()
RETURNS trigger
LANGUAGE plpgsql
AS $fn$
DECLARE
    other_org BIGINT;
    col TEXT;
    ref_table TEXT;
    ref_id BIGINT;
BEGIN
    FOR i IN 0 .. (TG_NARGS / 2) - 1 LOOP
        col := TG_ARGV[i * 2];
        ref_table := TG_ARGV[i * 2 + 1];
        EXECUTE format('SELECT ($1).%I::bigint', col) INTO ref_id USING NEW;
        IF ref_id IS NOT NULL THEN
            EXECUTE format('SELECT organization_id FROM %I WHERE id = $1', ref_table) INTO other_org USING ref_id;
            IF other_org IS DISTINCT FROM NEW.organization_id THEN
                RAISE EXCEPTION 'cross-tenant reference: %.% -> % belongs to another organization',
                    TG_TABLE_NAME, col, ref_table USING ERRCODE = 'foreign_key_violation';
            END IF;
        END IF;
    END LOOP;
    RETURN NEW;
END;
$fn$;

DO $$
DECLARE
    spec RECORD;
BEGIN
    FOR spec IN SELECT * FROM (VALUES
        ('workspace_documents',       ARRAY['matter_id', 'workspace_matters']),
        ('workspace_document_chunks', ARRAY['matter_id', 'workspace_matters', 'document_id', 'workspace_documents']),
        ('workspace_artifacts',       ARRAY['matter_id', 'workspace_matters', 'session_id', 'workspace_sessions']),
        ('workspace_sessions',        ARRAY['matter_id', 'workspace_matters']),
        ('workspace_messages',        ARRAY['session_id', 'workspace_sessions']),
        ('workspace_events',          ARRAY['matter_id', 'workspace_matters']),
        ('matter_assignments',        ARRAY['matter_id', 'workspace_matters']),
        ('authz_grants',              ARRAY['matter_id', 'workspace_matters']),
        ('ethical_walls',             ARRAY['matter_id', 'workspace_matters'])
    ) AS s(tbl, args) LOOP
        EXECUTE format('DROP TRIGGER IF EXISTS trg_same_org ON %I', spec.tbl);
        EXECUTE format(
            'CREATE TRIGGER trg_same_org BEFORE INSERT OR UPDATE ON %I FOR EACH ROW '
            'EXECUTE FUNCTION fn_assert_same_org(%s)',
            spec.tbl, (SELECT string_agg(quote_literal(a), ', ') FROM unnest(spec.args) a));
    END LOOP;
END $$;
