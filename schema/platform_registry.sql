-- ---------------------------------------------------------------------------
-- The product and capability registry: what this deployment actually has.
--
-- Apply with the other files in this folder. Re-runnable.
--
-- Depends on: nothing. Safe to apply before or after the other platform files.
-- ---------------------------------------------------------------------------
--
-- WHY THESE TABLES HOLD NO LIST OF THEIR OWN.
--
-- Nothing below is seeded here, and that is the point. The inventory of
-- products, professional ecosystems, personas and capabilities lives in
-- `Backend/product/catalog.py`, where each entry names the **evidence** that
-- proves it exists: a module that must import, a table or column that must be
-- present, an allowance the authorization vocabulary must define, a
-- configuration switch that must be on, a dependency probe that must not be
-- down. `product/service.py::sync()` projects that catalogue into these
-- tables.
--
-- A list seeded in SQL and a list written in Python are two lists, and two
-- lists drift. This repository has been caught by that class of bug more than
-- once. So the code declares what exists, the database records what an
-- administrator has done about it, and neither one can quietly contradict the
-- other: the effective state of a capability is whichever of the two is
-- **less** available.
--
-- That asymmetry is enforced here rather than left to the service. An
-- administrator's column (`admin_state`) accepts only states that restrict —
-- available, disabled_by_policy, deprecated, retired. There is no way to
-- write "implemented" into this database, because whether something is
-- implemented is not an administrative decision. It is a fact about the code,
-- and the code is read for it.

-- ---------------------------------------------------------------------------
-- Products
-- ---------------------------------------------------------------------------
-- A product is a surface a person works in: Database Search, Research Mode,
-- the Private Workspace, the Drafting Studio, Study Mode. Not a package and
-- not a route: the Command Center groups capabilities under the thing the
-- customer would name.
CREATE TABLE IF NOT EXISTS products (
    id              BIGSERIAL PRIMARY KEY,
    key             TEXT NOT NULL,
    name            TEXT NOT NULL,
    summary         TEXT,

    -- Who the surface is for. 'internal' products (the Command Center itself,
    -- provisioning) are listed so the registry is a complete inventory, and
    -- marked so a customer-facing count never includes them.
    audience        TEXT NOT NULL DEFAULT 'customer'
                    CHECK (audience IN ('customer', 'internal')),

    sort_order      INTEGER NOT NULL DEFAULT 100,
    -- FALSE once the code no longer declares it. Never deleted: a product
    -- that existed and was withdrawn is part of the record.
    in_catalog      BOOLEAN NOT NULL DEFAULT TRUE,
    synced_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE UNIQUE INDEX IF NOT EXISTS products_key_idx ON products (key);

-- ---------------------------------------------------------------------------
-- Professional ecosystems
-- ---------------------------------------------------------------------------
-- Legal, Corporate, Chartered Accountancy, Education. These are the same four
-- values `organization_profiles.sector` accepts, and the reason that column
-- could be added safely: an ecosystem is a description of a customer, not an
-- authorization discriminator. `organizations.org_type` stays structural.
--
-- A domain's own state is read from the catalogue like a capability's, and two
-- of the four are honestly unbuilt. An organization can be *classified*
-- corporate today and nothing more, which is 'scaffold_only' — a real state
-- with a real meaning, not a euphemism for coming soon.
CREATE TABLE IF NOT EXISTS professional_domains (
    id              BIGSERIAL PRIMARY KEY,
    key             TEXT NOT NULL,
    name            TEXT NOT NULL,
    summary         TEXT,
    sort_order      INTEGER NOT NULL DEFAULT 100,
    in_catalog      BOOLEAN NOT NULL DEFAULT TRUE,
    synced_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE UNIQUE INDEX IF NOT EXISTS professional_domains_key_idx ON professional_domains (key);

-- Which products serve which ecosystem. A join table rather than an array
-- column, so "what does a CA firm get" is a query.
CREATE TABLE IF NOT EXISTS product_domains (
    product_key     TEXT NOT NULL,
    domain_key      TEXT NOT NULL,
    PRIMARY KEY (product_key, domain_key)
);

-- ---------------------------------------------------------------------------
-- Personas
-- ---------------------------------------------------------------------------
-- An advocate, a firm partner, in-house counsel, a chartered accountant, a
-- student, a faculty member.
--
-- A PERSONA IS NOT A PERMISSION. Nothing in `authz/` reads this table, and
-- nothing may: permissions are the capability key spaces in
-- `authz/registry.py`, and a persona is a description of who someone is. The
-- specifications ask for personas so the Command Center can say which kinds of
-- person a surface was built for; letting one grant anything would hand the
-- product catalogue a second, softer authorization system. There is one, and
-- it is the engine.
CREATE TABLE IF NOT EXISTS personas (
    id              BIGSERIAL PRIMARY KEY,
    key             TEXT NOT NULL,
    name            TEXT NOT NULL,
    summary         TEXT,
    domain_key      TEXT,
    -- 'supported' where surfaces this persona uses exist today, 'planned'
    -- otherwise. Derived from the catalogue, not typed in.
    status          TEXT NOT NULL DEFAULT 'planned'
                    CHECK (status IN ('supported', 'planned')),
    sort_order      INTEGER NOT NULL DEFAULT 100,
    in_catalog      BOOLEAN NOT NULL DEFAULT TRUE,
    synced_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE UNIQUE INDEX IF NOT EXISTS personas_key_idx ON personas (key);

-- ---------------------------------------------------------------------------
-- Capabilities
-- ---------------------------------------------------------------------------
-- One row per thing the product can do, with a lifecycle state.
--
-- Three states per row, and the distinction between them is the whole design:
--
--   declared_state  what the catalogue claims, copied from the code
--   admin_state     what an administrator has decided, and only ever a
--                   restriction
--   (evidence)      what was actually found when the registry last looked
--
-- The effective state is the least available of the three. So a capability
-- cannot read as available because somebody set a column, and it cannot read
-- as available because a module exists while an administrator has turned it
-- off. Both have to agree, and the code has the last word on existence.
CREATE TABLE IF NOT EXISTS capability_registry (
    id               BIGSERIAL PRIMARY KEY,
    capability_uid   UUID NOT NULL DEFAULT gen_random_uuid(),
    key              TEXT NOT NULL,
    name             TEXT NOT NULL,
    summary          TEXT,
    product_key      TEXT,
    domains          TEXT[] NOT NULL DEFAULT '{}',

    declared_state   TEXT NOT NULL DEFAULT 'proposed'
                     CONSTRAINT capability_declared_state
                     CHECK (declared_state IN ('proposed', 'scaffold_only', 'not_implemented',
                                               'available', 'disabled_by_policy',
                                               'temporarily_unavailable', 'deprecated', 'retired')),

    -- Only restrictions. There is deliberately no path by which an
    -- administrator can declare something built. The constraint is named so
    -- that whoever trips over it is told which rule they met: an auto-named
    -- check says only that a value was wrong.
    admin_state      TEXT NOT NULL DEFAULT 'available'
                     CONSTRAINT capability_admin_state_restriction_only
                     CHECK (admin_state IN ('available', 'disabled_by_policy',
                                            'deprecated', 'retired')),
    state_reason     TEXT,
    state_changed_by BIGINT REFERENCES app_users(id) ON DELETE SET NULL,
    state_changed_at TIMESTAMPTZ,

    -- What the catalogue says proves this exists, as recorded at the last
    -- sync. Kept so the Command Center can show *why* something is
    -- unavailable without importing the catalogue into the browser.
    evidence         JSONB NOT NULL DEFAULT '[]'::jsonb,
    notes            TEXT,

    in_catalog       BOOLEAN NOT NULL DEFAULT TRUE,
    synced_at        TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    created_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),

    -- A restriction has a reason. An administrator who turns something off
    -- without saying why leaves the next reader guessing, and the next reader
    -- is usually the person asked why a customer cannot do something.
    CONSTRAINT capability_restriction_reasoned
        CHECK (admin_state = 'available'
               OR (state_reason IS NOT NULL AND length(btrim(state_reason)) >= 10))
);
CREATE UNIQUE INDEX IF NOT EXISTS capability_registry_key_idx ON capability_registry (key);
CREATE UNIQUE INDEX IF NOT EXISTS capability_registry_uid_idx ON capability_registry (capability_uid);
CREATE INDEX IF NOT EXISTS capability_registry_product_idx ON capability_registry (product_key);
CREATE INDEX IF NOT EXISTS capability_registry_restricted_idx
    ON capability_registry (admin_state) WHERE admin_state <> 'available';

-- What a capability needs before it can work. Declared in the catalogue and
-- projected here. A dependency that is not available pulls its dependents down
-- with it, so the registry cannot report that drafting works while the model
-- it drafts with is down.
CREATE TABLE IF NOT EXISTS capability_dependencies (
    capability_key  TEXT NOT NULL,
    depends_on_key  TEXT NOT NULL,
    PRIMARY KEY (capability_key, depends_on_key),
    CONSTRAINT dependency_not_self CHECK (capability_key <> depends_on_key)
);

-- ---------------------------------------------------------------------------
-- The record of state changes
-- ---------------------------------------------------------------------------
-- Append-only, by trigger. "This was switched off on the 14th by X, because Y"
-- is the answer to a question that gets asked under pressure, and a table a
-- later UPDATE can tidy is not an answer.
CREATE TABLE IF NOT EXISTS capability_state_events (
    id               BIGSERIAL PRIMARY KEY,
    capability_key   TEXT NOT NULL,
    from_state       TEXT,
    to_state         TEXT NOT NULL,
    reason           TEXT,
    actor_id         BIGINT REFERENCES app_users(id) ON DELETE SET NULL,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS capability_state_events_key_idx
    ON capability_state_events (capability_key, id DESC);

-- Append-only, with one exception that has to exist.
--
-- This table has no parent to cascade from — `capability_key` is text — so a
-- DELETE is always a rewrite and is always refused. But `actor_id` carries
-- `ON DELETE SET NULL`, and PostgreSQL implements that as an UPDATE against
-- this table. A trigger refusing every UPDATE therefore makes the key unable
-- to fire, and an account that ever changed a capability's state impossible to
-- erase. So the one allowed UPDATE is the key nulling the actor, with every
-- other column identical.
CREATE OR REPLACE FUNCTION fn_capability_state_events_immutable() RETURNS TRIGGER AS $fn$
BEGIN
    IF TG_OP = 'UPDATE'
       AND OLD.actor_id IS NOT NULL AND NEW.actor_id IS NULL
       AND to_jsonb(NEW) - 'actor_id' = to_jsonb(OLD) - 'actor_id' THEN
        RETURN NEW;
    END IF;
    RAISE EXCEPTION 'capability_state_events is append-only';
END;
$fn$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_capability_state_events_immutable ON capability_state_events;
CREATE TRIGGER trg_capability_state_events_immutable
    BEFORE UPDATE OR DELETE ON capability_state_events
    FOR EACH ROW EXECUTE FUNCTION fn_capability_state_events_immutable();

-- ---------------------------------------------------------------------------
-- Feature flags
-- ---------------------------------------------------------------------------
-- A FEATURE FLAG IS NOT A SECURITY BOUNDARY, and this table is built so that
-- it cannot become one.
--
-- A flag decides whether a surface is *offered* — a rollout to one firm first,
-- an operational switch, a kill switch for something misbehaving. Whether a
-- person may do a thing is the engine's answer, and the engine never reads a
-- flag. Three things hold that line:
--
--   * `key` may not begin with 'platform.' (the CHECK below), so a flag can
--     never be mistaken for a capability key;
--   * `product/flags.py` refuses a key that collides with any capability,
--     allowance or platform capability in `authz/registry.py`;
--   * nothing under `authz/` imports `product.flags`, which
--     `scratchpad/registry_check.py` asserts by reading the source.
--
-- A flag that is off hides a surface. It never grants one.
CREATE TABLE IF NOT EXISTS feature_flags (
    id              BIGSERIAL PRIMARY KEY,
    flag_uid        UUID NOT NULL DEFAULT gen_random_uuid(),
    key             TEXT NOT NULL,
    name            TEXT NOT NULL,
    description     TEXT,

    kind            TEXT NOT NULL DEFAULT 'rollout'
                    CHECK (kind IN ('rollout', 'operational', 'kill_switch')),

    -- 'off' for everyone, 'on' for everyone, or 'targeted': on only for the
    -- subjects listed in feature_flag_targets. There is no percentage rollout:
    -- a flag that is on for an unpredictable fraction of requests makes a bug
    -- report impossible to reproduce, and every real need here is "this firm
    -- first".
    state           TEXT NOT NULL DEFAULT 'off'
                    CHECK (state IN ('off', 'targeted', 'on')),

    -- What the flag affects, for the Command Center's cross-reference. A
    -- label, not a join: a flag may cover something with no capability row.
    capability_key  TEXT,

    created_by      BIGINT REFERENCES app_users(id) ON DELETE SET NULL,
    updated_by      BIGINT REFERENCES app_users(id) ON DELETE SET NULL,
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),

    CONSTRAINT flag_key_shape CHECK (key ~ '^[a-z][a-z0-9_]*([.][a-z0-9_]+)+$'),
    -- Written as a regex rather than NOT LIKE 'platform.' with a wildcard:
    -- these files are applied through `db.execute`, which interpolates, so a
    -- literal percent sign anywhere in the file makes the whole thing
    -- unapplyable. The same trap caught `platform_governance.sql` in a comment.
    CONSTRAINT flag_key_not_a_capability CHECK (key !~ '^platform[.]')
);
CREATE UNIQUE INDEX IF NOT EXISTS feature_flags_key_idx ON feature_flags (key);
CREATE UNIQUE INDEX IF NOT EXISTS feature_flags_uid_idx ON feature_flags (flag_uid);

CREATE TABLE IF NOT EXISTS feature_flag_targets (
    id              BIGSERIAL PRIMARY KEY,
    flag_id         BIGINT NOT NULL REFERENCES feature_flags(id) ON DELETE CASCADE,

    scope           TEXT NOT NULL CHECK (scope IN ('organization', 'user', 'plan')),
    organization_id BIGINT REFERENCES organizations(id) ON DELETE CASCADE,
    user_id         BIGINT REFERENCES app_users(id) ON DELETE CASCADE,
    plan_code       TEXT,

    -- An exception within a rollout: this organization is in, that one is
    -- explicitly out. An exclusion wins, so one firm can be held back from a
    -- flag that is on for its plan.
    enabled         BOOLEAN NOT NULL DEFAULT TRUE,

    -- A target may be temporary. Read with 'expires_at > NOW()' in the WHERE
    -- clause, never swept: the same rule the whole repository follows, because
    -- a sweeper that never runs must not extend anything.
    expires_at      TIMESTAMPTZ,
    reason          TEXT,
    created_by      BIGINT REFERENCES app_users(id) ON DELETE SET NULL,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),

    CONSTRAINT flag_target_one_subject CHECK (
        (scope = 'organization' AND organization_id IS NOT NULL AND user_id IS NULL AND plan_code IS NULL)
     OR (scope = 'user'         AND user_id IS NOT NULL AND organization_id IS NULL AND plan_code IS NULL)
     OR (scope = 'plan'         AND plan_code IS NOT NULL AND organization_id IS NULL AND user_id IS NULL)
    )
);
CREATE INDEX IF NOT EXISTS feature_flag_targets_flag_idx ON feature_flag_targets (flag_id, scope);
CREATE UNIQUE INDEX IF NOT EXISTS feature_flag_targets_org_idx
    ON feature_flag_targets (flag_id, organization_id) WHERE scope = 'organization';
CREATE UNIQUE INDEX IF NOT EXISTS feature_flag_targets_user_idx
    ON feature_flag_targets (flag_id, user_id) WHERE scope = 'user';
CREATE UNIQUE INDEX IF NOT EXISTS feature_flag_targets_plan_idx
    ON feature_flag_targets (flag_id, plan_code) WHERE scope = 'plan';

-- Every change to a flag, including the targeting. A kill switch that was
-- thrown and quietly thrown back is exactly the history an incident review
-- needs.
CREATE TABLE IF NOT EXISTS feature_flag_events (
    id              BIGSERIAL PRIMARY KEY,
    flag_id         BIGINT NOT NULL REFERENCES feature_flags(id) ON DELETE CASCADE,
    event           TEXT NOT NULL,
    from_state      TEXT,
    to_state        TEXT,
    detail          TEXT,
    actor_id        BIGINT REFERENCES app_users(id) ON DELETE SET NULL,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS feature_flag_events_flag_idx ON feature_flag_events (flag_id, id DESC);

-- Append-only, except when the flag itself goes away.
--
-- A trigger that refused every DELETE would make its own parent undeletable:
-- `ON DELETE CASCADE` is implemented as a delete against the child, so the
-- cascade would meet the trigger and a flag with any history could never be
-- removed. During a cascade the parent row is already gone when the child
-- delete runs, so the EXISTS below is false; a hand-written DELETE of one event
-- finds the flag and is refused.
CREATE OR REPLACE FUNCTION fn_feature_flag_events_immutable() RETURNS TRIGGER AS $fn$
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
        RAISE EXCEPTION 'feature_flag_events is append-only';
    END IF;
    IF EXISTS (SELECT 1 FROM feature_flags WHERE id = OLD.flag_id) THEN
        RAISE EXCEPTION 'a flag''s history cannot be removed while the flag exists';
    END IF;
    RETURN OLD;
END;
$fn$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_feature_flag_events_immutable ON feature_flag_events;
CREATE TRIGGER trg_feature_flag_events_immutable
    BEFORE UPDATE OR DELETE ON feature_flag_events
    FOR EACH ROW EXECUTE FUNCTION fn_feature_flag_events_immutable();

-- ---------------------------------------------------------------------------
-- Configuration history
-- ---------------------------------------------------------------------------
-- `platform_settings` is the knobs the Madhav.ai team turns: share durations,
-- grace periods, retention windows, the step-up window. It holds one row per
-- key and has never remembered what the value used to be, so "who shortened
-- the retention window, and to what" had no answer.
--
-- The history is written by a TRIGGER, not by the accessor. That is the
-- difference between a convention and a guarantee: `authz/settings.py::put`
-- is the usual writer, but a script, a migration or a psql session is not,
-- and every one of those is captured here too. The application cannot write a
-- setting without recording it, because it is not the thing doing the
-- recording.
CREATE TABLE IF NOT EXISTS platform_setting_versions (
    id              BIGSERIAL PRIMARY KEY,
    key             TEXT NOT NULL,
    version         INTEGER NOT NULL,
    value           JSONB NOT NULL,
    previous_value  JSONB,
    changed_by      BIGINT REFERENCES app_users(id) ON DELETE SET NULL,
    -- Why, when the writer said why. `settings.put(..., reason=...)` passes it
    -- through a transaction-local setting the trigger reads; a writer that
    -- says nothing leaves this NULL rather than inventing a sentence.
    reason          TEXT,
    changed_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE UNIQUE INDEX IF NOT EXISTS platform_setting_versions_key_version_idx
    ON platform_setting_versions (key, version);
CREATE INDEX IF NOT EXISTS platform_setting_versions_recent_idx
    ON platform_setting_versions (changed_at DESC);

CREATE OR REPLACE FUNCTION fn_platform_setting_version() RETURNS TRIGGER AS $fn$
DECLARE
    next_version INTEGER;
    why TEXT;
BEGIN
    -- Serialise per key, so two concurrent writes cannot both claim the same
    -- version number. Released when the writer's transaction ends. The same
    -- idiom `orchestration/audit.write` uses per tenant.
    PERFORM pg_advisory_xact_lock(hashtext('platform_setting:' || NEW.key));
    SELECT COALESCE(MAX(version), 0) + 1 INTO next_version
      FROM platform_setting_versions WHERE key = NEW.key;
    why := NULLIF(btrim(COALESCE(current_setting('madhav.setting_reason', true), '')), '');
    INSERT INTO platform_setting_versions (key, version, value, previous_value, changed_by, reason)
    VALUES (NEW.key, next_version, NEW.value,
            CASE WHEN TG_OP = 'UPDATE' THEN OLD.value ELSE NULL END,
            NEW.updated_by, why);
    RETURN NULL;
END;
$fn$ LANGUAGE plpgsql;

-- Two triggers rather than one, because a trigger's WHEN clause can see only
-- NEW and OLD — TG_OP is available inside the function body and not in the
-- condition, so "on insert, or on an update that changed something" cannot be
-- written as a single condition. Splitting it keeps the filter in the
-- database: an UPDATE that rewrites a setting to the value it already had
-- records nothing, so the history is changes and not writes.
DROP TRIGGER IF EXISTS trg_platform_setting_version ON platform_settings;
DROP TRIGGER IF EXISTS trg_platform_setting_version_insert ON platform_settings;
CREATE TRIGGER trg_platform_setting_version_insert
    AFTER INSERT ON platform_settings
    FOR EACH ROW EXECUTE FUNCTION fn_platform_setting_version();

DROP TRIGGER IF EXISTS trg_platform_setting_version_update ON platform_settings;
CREATE TRIGGER trg_platform_setting_version_update
    AFTER UPDATE ON platform_settings
    FOR EACH ROW
    WHEN (NEW.value IS DISTINCT FROM OLD.value)
    EXECUTE FUNCTION fn_platform_setting_version();

-- A version row is the record of a change that happened. Nothing edits it.
-- Append-only, except for the key nulling `changed_by` when that account is
-- erased — which is an UPDATE, and which a trigger refusing every UPDATE would
-- make impossible, taking the ability to delete an account with it. The value
-- and what it replaced are untouched by that: `to_jsonb` compares the rest of
-- the row exactly.
CREATE OR REPLACE FUNCTION fn_platform_setting_versions_immutable() RETURNS TRIGGER AS $fn$
BEGIN
    IF TG_OP = 'UPDATE'
       AND OLD.changed_by IS NOT NULL AND NEW.changed_by IS NULL
       AND to_jsonb(NEW) - 'changed_by' = to_jsonb(OLD) - 'changed_by' THEN
        RETURN NEW;
    END IF;
    RAISE EXCEPTION 'platform_setting_versions is append-only';
END;
$fn$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_platform_setting_versions_immutable ON platform_setting_versions;
CREATE TRIGGER trg_platform_setting_versions_immutable
    BEFORE UPDATE OR DELETE ON platform_setting_versions
    FOR EACH ROW EXECUTE FUNCTION fn_platform_setting_versions_immutable();
