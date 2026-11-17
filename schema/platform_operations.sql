-- ---------------------------------------------------------------------------
-- Running the service: what went wrong, and who asked about it.
--
-- Apply with the other files in this folder. Re-runnable.
--
-- Depends on: nothing. `support_grants` is used if present (schema/support_access.sql)
-- and the link is left NULL when it is not.
-- ---------------------------------------------------------------------------
--
-- WHAT IS ALREADY HERE, AND IS NOT REPEATED.
--
-- Jobs, workflows, dead letters, queue depth, breakers, dependency probes,
-- operation definitions and the audit chain all exist in `orch_*` and
-- `dependency_health`, and all of them are route-exposed. What was missing on
-- that side is a view **across** tenants: every existing route is scoped to one
-- organization, which is right for a customer looking at their own work and
-- useless to a staff engineer asking "what is failing". That needs no new
-- table — only a query and a rule about what it may show — so there is none
-- here.
--
-- What needed storing is the two things with no home at all: an incident, and
-- a support case.
--
-- DELIBERATELY NOT HERE: `internal_tasks` and `runbooks`. A task list and a
-- document store are both real things to want and neither is operations
-- tooling: the first is a to-do list and the second is a wiki, and building
-- either here would be a scaffold with a Command Center page in front of it.

-- ---------------------------------------------------------------------------
-- Incidents
-- ---------------------------------------------------------------------------
-- A service problem, from noticing it to being done with it.
--
-- NO CUSTOMER CONTENT. An incident names dependencies, operations and
-- organizations — never a matter, a document, a draft or anything written in
-- one. That is not a convention here: `scratchpad/authz_leakage_check.py`
-- fails the build if any module behind the `/platform` API reads a tenant
-- table, and `operations/` is one of those modules.
--
-- There is no `reference` column. A readable reference (INC-2026-0007) is
-- derived from the id and the date when it is read: storing it would mean a
-- second source of truth for a label, and `to_char` is stable rather than
-- immutable so PostgreSQL would refuse it in a generated column anyway — the
-- same wall `approval_requests` met in schema/platform_governance.sql.
CREATE TABLE IF NOT EXISTS incidents (
    id              BIGSERIAL PRIMARY KEY,
    incident_uid    UUID NOT NULL DEFAULT gen_random_uuid(),

    title           TEXT NOT NULL,
    -- sev1 is "customers cannot work", sev4 is "somebody should look at this".
    -- Four levels, because a scale with more than four is a scale nobody uses
    -- the middle of.
    severity        TEXT NOT NULL DEFAULT 'sev3'
                    CONSTRAINT incident_severity
                    CHECK (severity IN ('sev1', 'sev2', 'sev3', 'sev4')),
    -- Follows the shape every status page uses, because that is the shape
    -- people already read: investigating -> identified -> monitoring ->
    -- resolved. `resolved` is terminal.
    status          TEXT NOT NULL DEFAULT 'investigating'
                    CONSTRAINT incident_status
                    CHECK (status IN ('investigating', 'identified', 'monitoring', 'resolved')),

    summary         TEXT,
    -- What is affected, by the names this system already uses: a dependency
    -- probe ('ollama', 'pgvector'), an operation ('search.research'), or a
    -- product surface. Names, never a tenant's work.
    affected        TEXT[] NOT NULL DEFAULT '{}',
    -- Whether customers could tell. Separate from severity on purpose: a sev2
    -- nobody noticed and a sev3 everybody noticed are different conversations.
    customer_impact BOOLEAN NOT NULL DEFAULT FALSE,

    owner_user_id   BIGINT REFERENCES app_users(id) ON DELETE SET NULL,
    -- When it started, as opposed to when somebody noticed. Both, because the
    -- gap between them is the thing worth improving.
    started_at      TIMESTAMPTZ,
    detected_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    resolved_at     TIMESTAMPTZ,

    created_by      BIGINT REFERENCES app_users(id) ON DELETE SET NULL,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),

    CONSTRAINT incident_titled CHECK (length(btrim(title)) >= 8),
    CONSTRAINT incident_resolved_is_timed
        CHECK ((status = 'resolved') = (resolved_at IS NOT NULL)),
    CONSTRAINT incident_started_before_detected
        CHECK (started_at IS NULL OR started_at <= detected_at)
);
CREATE UNIQUE INDEX IF NOT EXISTS incidents_uid_idx ON incidents (incident_uid);
CREATE INDEX IF NOT EXISTS incidents_open_idx
    ON incidents (severity, detected_at DESC) WHERE status <> 'resolved';
CREATE INDEX IF NOT EXISTS incidents_recent_idx ON incidents (detected_at DESC);

-- Every step of one incident. This is the timeline a review is written from,
-- so it cannot be tidied afterwards.
CREATE TABLE IF NOT EXISTS incident_events (
    id              BIGSERIAL PRIMARY KEY,
    incident_id     BIGINT NOT NULL REFERENCES incidents(id) ON DELETE CASCADE,
    event           TEXT NOT NULL,
    detail          TEXT,
    actor_id        BIGINT REFERENCES app_users(id) ON DELETE SET NULL,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS incident_events_incident_idx ON incident_events (incident_id, id);

-- Append-only, except when the incident itself goes away.
--
-- A trigger refusing every DELETE would make its own parent undeletable:
-- `ON DELETE CASCADE` is implemented as a delete against the child, so the
-- cascade meets the trigger. That fault was shipped twice before it was
-- noticed — once in `feature_flag_events` and once in `billing_refund_events`
-- — so it is written the same careful way here. During a cascade the parent is
-- already gone when the child delete runs, so the EXISTS is false; a
-- hand-written delete of one line finds the incident and is refused.
CREATE OR REPLACE FUNCTION fn_incident_events_immutable() RETURNS TRIGGER AS $fn$
BEGIN
    IF TG_OP = 'UPDATE' THEN
        -- The one UPDATE that is allowed, and it is not a rewrite: the foreign
        -- key nulling actor_id because that account was erased. Everything
        -- else about the row has to be identical, which `to_jsonb` compares
        -- exactly without naming columns a later ALTER might add.
        --
        -- Without this the key's own ON DELETE SET NULL is refused, and an
        -- account that ever wrote a line here can never be deleted — a
        -- constraint that cannot fire, and a privacy erasure that cannot
        -- complete.
        IF OLD.actor_id IS NOT NULL AND NEW.actor_id IS NULL
           AND to_jsonb(NEW) - 'actor_id' = to_jsonb(OLD) - 'actor_id' THEN
            RETURN NEW;
        END IF;
        RAISE EXCEPTION 'incident_events is append-only';
    END IF;
    IF EXISTS (SELECT 1 FROM incidents WHERE id = OLD.incident_id) THEN
        RAISE EXCEPTION 'an incident timeline cannot be rewritten while the incident exists';
    END IF;
    RETURN OLD;
END;
$fn$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_incident_events_immutable ON incident_events;
CREATE TRIGGER trg_incident_events_immutable
    BEFORE UPDATE OR DELETE ON incident_events
    FOR EACH ROW EXECUTE FUNCTION fn_incident_events_immutable();

-- ---------------------------------------------------------------------------
-- Support cases
-- ---------------------------------------------------------------------------
-- Somebody asked for help, and what was done about it.
--
-- A SUPPORT CASE IS NOT A WAY INTO A WORKSPACE, and the design says so rather
-- than hoping. If helping needs looking at the customer's own records, that is
-- a **support grant** — scoped to one organization and optionally one matter,
-- time-limited, approved by a second person, every read logged, and the
-- customer told. `support_grant_id` links the case to that grant, so the case
-- records *that* access was needed and when, without being the access.
--
-- `subject` and the notes are staff-authored operational text. Nothing in this
-- repository copies a matter title, a document name or a client into them, and
-- `operations/` cannot read a tenant table at all. A person can still type
-- whatever they like into a free-text field, which is worth saying plainly
-- rather than implying the column is somehow safe: the structural guarantee is
-- that the system never puts customer content there, not that a human cannot.
CREATE TABLE IF NOT EXISTS support_cases (
    id              BIGSERIAL PRIMARY KEY,
    case_uid        UUID NOT NULL DEFAULT gen_random_uuid(),

    -- The organization it is about. NULL for a case about the platform itself,
    -- or about somebody with no workspace yet.
    organization_id BIGINT REFERENCES organizations(id) ON DELETE SET NULL,
    -- Who asked, when they have an account. An address otherwise, because
    -- somebody who cannot sign in is exactly who writes to support.
    reporter_id     BIGINT REFERENCES app_users(id) ON DELETE SET NULL,
    reporter_email  TEXT,

    subject         TEXT NOT NULL,
    status          TEXT NOT NULL DEFAULT 'open'
                    CONSTRAINT support_case_status
                    CHECK (status IN ('open', 'waiting_on_customer', 'waiting_on_us',
                                      'resolved', 'closed')),
    priority        TEXT NOT NULL DEFAULT 'normal'
                    CONSTRAINT support_case_priority
                    CHECK (priority IN ('low', 'normal', 'high', 'urgent')),

    owner_user_id   BIGINT REFERENCES app_users(id) ON DELETE SET NULL,
    -- The incident this case turned out to be about, when several cases are
    -- one problem. Set to NULL rather than cascading: closing an incident does
    -- not erase the cases that reported it.
    incident_id     BIGINT REFERENCES incidents(id) ON DELETE SET NULL,
    -- The support grant that was needed to look into it, if one was. The link
    -- is the record that access happened; the grant itself is what authorized
    -- it. No FK, because support_access.sql may not be applied and a case must
    -- not depend on it.
    support_grant_uid UUID,

    created_by      BIGINT REFERENCES app_users(id) ON DELETE SET NULL,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    resolved_at     TIMESTAMPTZ,

    CONSTRAINT support_case_subject CHECK (length(btrim(subject)) >= 8),
    CONSTRAINT support_case_resolved_is_timed
        CHECK ((status IN ('resolved', 'closed')) = (resolved_at IS NOT NULL)),
    -- A case is about somebody. One of the three ways of saying who.
    CONSTRAINT support_case_has_a_subject
        CHECK (organization_id IS NOT NULL OR reporter_id IS NOT NULL
               OR reporter_email IS NOT NULL)
);
CREATE UNIQUE INDEX IF NOT EXISTS support_cases_uid_idx ON support_cases (case_uid);
CREATE INDEX IF NOT EXISTS support_cases_open_idx
    ON support_cases (priority, created_at) WHERE status NOT IN ('resolved', 'closed');
CREATE INDEX IF NOT EXISTS support_cases_org_idx
    ON support_cases (organization_id, created_at DESC);
CREATE INDEX IF NOT EXISTS support_cases_incident_idx
    ON support_cases (incident_id) WHERE incident_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS support_case_notes (
    id              BIGSERIAL PRIMARY KEY,
    case_id         BIGINT NOT NULL REFERENCES support_cases(id) ON DELETE CASCADE,
    note            TEXT NOT NULL,
    event           TEXT NOT NULL DEFAULT 'note',
    actor_id        BIGINT REFERENCES app_users(id) ON DELETE SET NULL,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS support_case_notes_case_idx ON support_case_notes (case_id, id);

CREATE OR REPLACE FUNCTION fn_support_case_notes_immutable() RETURNS TRIGGER AS $fn$
BEGIN
    IF TG_OP = 'UPDATE' THEN
        -- The one UPDATE that is allowed, and it is not a rewrite: the foreign
        -- key nulling actor_id because that account was erased. Everything
        -- else about the row has to be identical, which `to_jsonb` compares
        -- exactly without naming columns a later ALTER might add.
        --
        -- Without this the key's own ON DELETE SET NULL is refused, and an
        -- account that ever wrote a line here can never be deleted — a
        -- constraint that cannot fire, and a privacy erasure that cannot
        -- complete.
        IF OLD.actor_id IS NOT NULL AND NEW.actor_id IS NULL
           AND to_jsonb(NEW) - 'actor_id' = to_jsonb(OLD) - 'actor_id' THEN
            RETURN NEW;
        END IF;
        RAISE EXCEPTION 'support_case_notes is append-only';
    END IF;
    IF EXISTS (SELECT 1 FROM support_cases WHERE id = OLD.case_id) THEN
        RAISE EXCEPTION 'a case note cannot be removed while the case exists';
    END IF;
    RETURN OLD;
END;
$fn$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_support_case_notes_immutable ON support_case_notes;
CREATE TRIGGER trg_support_case_notes_immutable
    BEFORE UPDATE OR DELETE ON support_case_notes
    FOR EACH ROW EXECUTE FUNCTION fn_support_case_notes_immutable();
