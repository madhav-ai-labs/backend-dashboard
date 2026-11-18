-- ---------------------------------------------------------------------------
-- A person asked what we hold about them, or to be forgotten.
--
-- Apply with the other files in this folder. Re-runnable.
--
-- Depends on: nothing. Links to `export_jobs` and `deletion_requests` by uid
-- where they exist, without a foreign key, so a step can name work done by a
-- part of the system that is not installed on every deployment.
-- ---------------------------------------------------------------------------
--
-- WHAT THIS IS, AND WHAT IT IS NOT.
--
-- The machinery that *answers* a data-subject request already exists and is
-- tested: `exports/service.py` builds a scoped export of everything the asker
-- can reach, `account/service.py::export_account` does the same for one
-- account, `retention/deletion.py` removes a thing from every store with one
-- recorded step per store, and `account/deletion.py` closes an account. None
-- of that is reimplemented here.
--
-- What was missing is the **obligation**: that somebody asked, on a date, with
-- a clock running, and what was done about it. A request handled perfectly and
-- recorded nowhere cannot be shown to have been handled at all.
--
-- THE DEADLINE IS A CONFIGURED POLICY, NOT A STATUTORY CLAIM.
--
-- `due_at` is set from the `privacy.response_days` platform setting. This
-- repository does not state how long the law allows — the risk register that
-- would say is not on disk, and inventing a statutory period in a schema file
-- is exactly the kind of confident wrongness a compliance surface must not
-- have. The Command Center says the deadline is a setting and shows what it is
-- set to.

-- ---------------------------------------------------------------------------
-- The request
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS privacy_requests (
    id              BIGSERIAL PRIMARY KEY,
    request_uid     UUID NOT NULL DEFAULT gen_random_uuid(),

    -- What was asked for. The six shapes a data-subject request takes; which
    -- of them a given law grants is counsel's question, and the product's job
    -- is to be able to do each one and to say which was asked.
    kind            TEXT NOT NULL
                    CONSTRAINT privacy_kind
                    CHECK (kind IN ('access', 'erasure', 'rectification', 'portability',
                                    'restriction', 'objection')),

    -- Who asked. An account where there is one, and an address otherwise —
    -- somebody asking to be forgotten may have no account left to ask from.
    subject_user_id BIGINT REFERENCES app_users(id) ON DELETE SET NULL,
    subject_email   TEXT,
    -- The workspace it concerns, when it concerns one. A request about a
    -- person's own account belongs to no organization.
    organization_id BIGINT REFERENCES organizations(id) ON DELETE SET NULL,

    status          TEXT NOT NULL DEFAULT 'received'
                    CONSTRAINT privacy_status
                    CHECK (status IN ('received', 'identity_unverified', 'in_progress',
                                      'awaiting_subject', 'fulfilled', 'refused', 'withdrawn')),
    -- Why, when it was refused. Required by the CHECK below, because a refusal
    -- with no stated ground is the one answer nobody can defend later.
    outcome_note    TEXT,

    received_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    -- Set from the `privacy.response_days` setting when the request is logged.
    -- A date, not a rule: changing the setting later does not silently move
    -- the deadline of a request already running.
    due_at          TIMESTAMPTZ NOT NULL,
    closed_at       TIMESTAMPTZ,

    -- Whether the asker was shown to be who they said. A request to erase
    -- somebody else's data is the obvious attack, so this is its own column
    -- and its own status rather than a note.
    identity_verified_at    TIMESTAMPTZ,
    identity_verified_how   TEXT
                    CONSTRAINT privacy_identity_method
                    CHECK (identity_verified_how IS NULL
                           OR identity_verified_how IN ('signed_in', 'email', 'manual')),

    logged_by       BIGINT REFERENCES app_users(id) ON DELETE SET NULL,
    notes           TEXT,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),

    -- One of the two must be set, and this constraint is coupled to
    -- `subject_user_id`'s ON DELETE SET NULL in a way worth stating plainly:
    -- if a request is logged with only an account id, erasing that account
    -- nulls it, leaves neither column set, and the delete is **refused**. The
    -- record of an erasure request would be the thing preventing the erasure.
    --
    -- `trust/privacy.py::log` therefore always snapshots the address when it
    -- resolves an account, so the row survives the account. Do not remove that
    -- snapshot without also relaxing this.
    CONSTRAINT privacy_has_a_subject
        CHECK (subject_user_id IS NOT NULL OR subject_email IS NOT NULL),
    CONSTRAINT privacy_closed_is_timed
        CHECK ((status IN ('fulfilled', 'refused', 'withdrawn')) = (closed_at IS NOT NULL)),
    CONSTRAINT privacy_refusal_is_reasoned
        CHECK (status <> 'refused' OR length(btrim(COALESCE(outcome_note, ''))) >= 20),
    CONSTRAINT privacy_identity_complete
        CHECK ((identity_verified_at IS NULL) = (identity_verified_how IS NULL)),
    CONSTRAINT privacy_due_after_received CHECK (due_at > received_at)
);
CREATE UNIQUE INDEX IF NOT EXISTS privacy_requests_uid_idx ON privacy_requests (request_uid);
CREATE INDEX IF NOT EXISTS privacy_requests_open_idx
    ON privacy_requests (due_at) WHERE status NOT IN ('fulfilled', 'refused', 'withdrawn');
CREATE INDEX IF NOT EXISTS privacy_requests_subject_idx
    ON privacy_requests (subject_user_id, received_at DESC);
CREATE INDEX IF NOT EXISTS privacy_requests_org_idx
    ON privacy_requests (organization_id, received_at DESC);

-- ---------------------------------------------------------------------------
-- What was done about it
-- ---------------------------------------------------------------------------
-- One row per step, the shape `deletion_requests` already proved: a long
-- obligation made of recorded pieces, each of which either happened or did
-- not. The difference is that a step here mostly *names work done elsewhere* —
-- an export job, a deletion request — rather than doing it, because that work
-- already exists and is already tested.
--
-- `evidence_uid` is the uid of that work, with no foreign key: the export and
-- retention tables belong to parts of the system a deployment may not have,
-- and a privacy record must not depend on them to exist.
CREATE TABLE IF NOT EXISTS privacy_request_steps (
    id              BIGSERIAL PRIMARY KEY,
    request_id      BIGINT NOT NULL REFERENCES privacy_requests(id) ON DELETE CASCADE,

    step            TEXT NOT NULL,
    state           TEXT NOT NULL DEFAULT 'done'
                    CONSTRAINT privacy_step_state
                    CHECK (state IN ('done', 'not_applicable', 'blocked', 'failed')),
    detail          TEXT,
    -- What proves it: an export job's uid, a deletion request's uid, an audit
    -- event's uid. Named rather than copied, so the evidence stays where it is
    -- maintained.
    evidence_kind   TEXT,
    evidence_uid    TEXT,

    actor_id        BIGINT REFERENCES app_users(id) ON DELETE SET NULL,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),

    CONSTRAINT privacy_step_blocked_is_explained
        CHECK (state NOT IN ('blocked', 'failed')
               OR length(btrim(COALESCE(detail, ''))) >= 10),
    CONSTRAINT privacy_step_evidence_complete
        CHECK ((evidence_kind IS NULL) = (evidence_uid IS NULL))
);
CREATE INDEX IF NOT EXISTS privacy_request_steps_idx
    ON privacy_request_steps (request_id, id);

-- Append-only while the request exists, and removed with it. The cascade rule
-- the hard way: a trigger refusing every DELETE makes its own parent
-- undeletable, which was shipped twice before it was noticed.
CREATE OR REPLACE FUNCTION fn_privacy_request_steps_immutable() RETURNS TRIGGER AS $fn$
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
        RAISE EXCEPTION 'privacy_request_steps is append-only';
    END IF;
    IF EXISTS (SELECT 1 FROM privacy_requests WHERE id = OLD.request_id) THEN
        RAISE EXCEPTION 'a step cannot be removed while its privacy request exists';
    END IF;
    RETURN OLD;
END;
$fn$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_privacy_request_steps_immutable ON privacy_request_steps;
CREATE TRIGGER trg_privacy_request_steps_immutable
    BEFORE UPDATE OR DELETE ON privacy_request_steps
    FOR EACH ROW EXECUTE FUNCTION fn_privacy_request_steps_immutable();

-- The default response window, as a setting rather than a constant. The
-- Command Center shows it as the configured policy it is.
INSERT INTO platform_settings (key, value) VALUES
    ('privacy.response_days', '30'::jsonb)
ON CONFLICT (key) DO NOTHING;
