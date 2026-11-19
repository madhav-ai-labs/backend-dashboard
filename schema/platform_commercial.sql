-- ---------------------------------------------------------------------------
-- The two commercial decisions that move value, and the records that bind them.
--
-- Apply with the other files in this folder. Re-runnable.
--
-- Depends on: schema/commercial.sql (billing_payments). Safe to apply before or
-- after the other platform files.
-- ---------------------------------------------------------------------------
--
-- WHAT IS ALREADY HERE, AND IS NOT REPEATED.
--
-- `schema/commercial.sql` holds the plan catalogue and its versions, the
-- subscriptions, the payments, the provider event log, the enterprise
-- contracts and the entitlement with its immutable version history. All of it
-- works. Nothing below replaces any of it.
--
-- What was missing is the two things staff do that take value out or give it
-- away: a refund, and free access. Neither existed in any form — not a table,
-- not a column, not a provider call. The capability names were declared and
-- had nothing behind them.

-- ---------------------------------------------------------------------------
-- Refunds
-- ---------------------------------------------------------------------------
-- A refund is the only action in this system that moves money outward, and the
-- only one that cannot be undone by taking it back. So it is the one that is
-- bound hardest:
--
--   * two people, and never the same one twice — `refund_no_self_decision`,
--     matching `approval_no_self_decision` and `support_grants` before it. The
--     service checks it, the UPDATE carries it in its WHERE clause, and this
--     CHECK is the floor under both;
--   * a stated reason with a floor, because "refunded" with no reason is
--     indistinguishable from a mistake to whoever reads it next;
--   * an amount in paise, never a float, and never more than the payment
--     captured minus what has already been returned — counted under an
--     advisory lock in the same transaction, the way seats are;
--   * the fields that decide the money are frozen after insert, so an approved
--     refund cannot be edited into a larger one.
CREATE TABLE IF NOT EXISTS billing_refunds (
    id                  BIGSERIAL PRIMARY KEY,
    refund_uid          UUID NOT NULL DEFAULT gen_random_uuid(),

    -- RESTRICT, not CASCADE: a payment with a refund against it is not a row
    -- anything should be able to remove quietly.
    payment_id          BIGINT NOT NULL REFERENCES billing_payments(id) ON DELETE RESTRICT,
    organization_id     BIGINT NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,

    amount_paise        BIGINT NOT NULL CHECK (amount_paise > 0),
    currency            TEXT NOT NULL DEFAULT 'INR',

    -- Copied from the payment, not from the current settings: a refund of a
    -- test-mode payment stays visibly test-mode for ever, however the
    -- deployment is configured later.
    provider            TEXT NOT NULL,
    mode                TEXT NOT NULL CHECK (mode IN ('test', 'live')),

    reason              TEXT NOT NULL,

    -- requested  -> rejected | cancelled | approved
    -- approved   -> processing            (handed to the provider)
    -- processing -> refunded | failed
    --
    -- `processing` is a real state and not a transient one. It means the
    -- provider was called and the answer is not known yet, which is a thing a
    -- person has to resolve — the money may or may not have moved. Collapsing
    -- it into failed would invite a second attempt at a refund that already
    -- went through.
    status              TEXT NOT NULL DEFAULT 'requested'
                        CONSTRAINT refund_status
                        CHECK (status IN ('requested', 'rejected', 'cancelled', 'approved',
                                          'processing', 'refunded', 'failed')),

    requested_by        BIGINT NOT NULL REFERENCES app_users(id) ON DELETE RESTRICT,
    requested_at        TIMESTAMPTZ NOT NULL DEFAULT NOW(),

    decided_by          BIGINT REFERENCES app_users(id) ON DELETE SET NULL,
    decided_at          TIMESTAMPTZ,
    decision_reason     TEXT,

    provider_refund_id  TEXT,
    -- Stamped when the row is created, so a retry sends the same key. The
    -- unique index below means one refund row can only ever be one refund.
    idempotency_key     TEXT NOT NULL,
    last_error          TEXT,
    sent_at             TIMESTAMPTZ,
    completed_at        TIMESTAMPTZ,

    CONSTRAINT refund_no_self_decision
        CHECK (decided_by IS NULL OR decided_by <> requested_by),
    -- A decision is proved by its **timestamp**, not by the decider's row
    -- still existing. `decided_by` carries ON DELETE SET NULL, so an account
    -- erased after deciding a refund nulls it — and a constraint written as
    -- `(decided_by IS NULL) = (decided_at IS NULL)` made that erasure
    -- impossible, which is the cascade trap of the earlier audit arriving
    -- through a CHECK instead of a trigger.
    --
    -- So: a decider implies a timestamp, and a timestamp without a decider is
    -- allowed and means "decided by an account since erased". Who decided is
    -- also in the audit chain, which is never deleted.
    CONSTRAINT refund_decision_complete
        CHECK (decided_by IS NULL OR decided_at IS NOT NULL),
    CONSTRAINT refund_decided_before_approval
        CHECK (status NOT IN ('approved', 'processing', 'refunded', 'failed')
               OR decided_at IS NOT NULL),
    CONSTRAINT refund_terminal_is_timed
        CHECK (status NOT IN ('refunded', 'failed') OR completed_at IS NOT NULL),
    CONSTRAINT refund_reason_said
        CHECK (length(btrim(reason)) >= 20)
);
CREATE UNIQUE INDEX IF NOT EXISTS billing_refunds_uid_idx ON billing_refunds (refund_uid);
CREATE UNIQUE INDEX IF NOT EXISTS billing_refunds_idempotency_idx
    ON billing_refunds (payment_id, idempotency_key);
-- A provider's own refund id, once, so a replayed webhook or a retry that did
-- in fact reach the provider cannot be recorded twice.
CREATE UNIQUE INDEX IF NOT EXISTS billing_refunds_provider_idx
    ON billing_refunds (provider, mode, provider_refund_id)
    WHERE provider_refund_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS billing_refunds_payment_idx ON billing_refunds (payment_id);
CREATE INDEX IF NOT EXISTS billing_refunds_org_idx
    ON billing_refunds (organization_id, requested_at DESC);
CREATE INDEX IF NOT EXISTS billing_refunds_open_idx
    ON billing_refunds (status, requested_at)
    WHERE status IN ('requested', 'approved', 'processing');

-- What a refund is *for* cannot change after it is asked for. Without this, a
-- refund approved for 500 rupees could be edited to 50,000 before it was sent,
-- and the approval would still look like an approval.
CREATE OR REPLACE FUNCTION fn_billing_refunds_frozen() RETURNS TRIGGER AS $fn$
BEGIN
    IF NEW.payment_id IS DISTINCT FROM OLD.payment_id
       OR NEW.organization_id IS DISTINCT FROM OLD.organization_id
       OR NEW.amount_paise IS DISTINCT FROM OLD.amount_paise
       OR NEW.currency IS DISTINCT FROM OLD.currency
       OR NEW.requested_by IS DISTINCT FROM OLD.requested_by
       OR NEW.idempotency_key IS DISTINCT FROM OLD.idempotency_key THEN
        RAISE EXCEPTION 'what a refund is for cannot be changed after it is requested';
    END IF;
    RETURN NEW;
END;
$fn$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_billing_refunds_frozen ON billing_refunds;
CREATE TRIGGER trg_billing_refunds_frozen
    BEFORE UPDATE ON billing_refunds
    FOR EACH ROW EXECUTE FUNCTION fn_billing_refunds_frozen();

-- Each step of one refund, append-only. "Asked on the 2nd, approved by someone
-- else on the 3rd, sent, confirmed" is the record, and a table a later UPDATE
-- could tidy is not a record.
CREATE TABLE IF NOT EXISTS billing_refund_events (
    id                  BIGSERIAL PRIMARY KEY,
    refund_id           BIGINT NOT NULL REFERENCES billing_refunds(id) ON DELETE CASCADE,
    event               TEXT NOT NULL,
    detail              TEXT,
    actor_id            BIGINT REFERENCES app_users(id) ON DELETE SET NULL,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS billing_refund_events_refund_idx
    ON billing_refund_events (refund_id, id);

-- Append-only, with one exception that has to exist: the refund itself going
-- away, which is how an organization is erased.
--
-- A trigger that refused every DELETE would make its own parent undeletable —
-- `ON DELETE CASCADE` is implemented as a delete against the child, so the
-- cascade would hit the trigger and an organization with a refund against it
-- could never be removed. That is not append-only, it is a legal hold nobody
-- asked for, and it would break the deletion graph.
--
-- So the rule is exact: a step may be removed only once the refund it describes
-- is already gone. During a cascade the parent row has been deleted before the
-- child delete runs, so the EXISTS below is false; for a hand-written DELETE of
-- one event it is true and the delete is refused. The tamper-evident record of
-- a refund is `audit_events`, which is hash-chained and keeps its own rows
-- whatever happens here.
CREATE OR REPLACE FUNCTION fn_billing_refund_events_immutable() RETURNS TRIGGER AS $fn$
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
        RAISE EXCEPTION 'billing_refund_events is append-only';
    END IF;
    IF EXISTS (SELECT 1 FROM billing_refunds WHERE id = OLD.refund_id) THEN
        RAISE EXCEPTION 'a step in a refund''s record cannot be removed while the refund exists';
    END IF;
    RETURN OLD;
END;
$fn$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_billing_refund_events_immutable ON billing_refund_events;
CREATE TRIGGER trg_billing_refund_events_immutable
    BEFORE UPDATE OR DELETE ON billing_refund_events
    FOR EACH ROW EXECUTE FUNCTION fn_billing_refund_events_immutable();

-- ---------------------------------------------------------------------------
-- Complimentary access
-- ---------------------------------------------------------------------------
-- Free access, granted deliberately: an extension while a problem is sorted
-- out, a pilot, an apology. The entitlement itself still goes through
-- `authz/entitlements.py::apply`, which is the single writer of
-- `org_entitlements` and appends to the immutable version history. This table
-- records the *decision* and, crucially, what to put back.
--
-- WHY THE PREVIOUS PLAN IS STORED HERE.
--
-- An entitlement is materialised, not derived on read: the engine reads
-- `org_entitlements` on every request and must not have to reason about
-- grants. So when free access ends, something has to restore what was there
-- before — and it can only do that if what was there before was written down
-- at the time. Reading it back off the version history would mean deciding
-- which historical version counted, which is a judgement nothing should be
-- making about somebody's plan.
--
-- This is the one place in the Command Center where an expiry is **not** in
-- the WHERE clause of every read, and the reason is worth stating plainly: a
-- grant that has run out but whose maintenance pass has not run yet leaves a
-- customer with access they are no longer entitled to. That fails open
-- commercially, which costs money and nothing else. The alternative — deriving
-- the entitlement through a grant lookup on the hot path — would put a
-- commercial table between every request and its authorization, and that fails
-- in the direction that locks firms out of their own work.
CREATE TABLE IF NOT EXISTS complimentary_grants (
    id                  BIGSERIAL PRIMARY KEY,
    grant_uid           UUID NOT NULL DEFAULT gen_random_uuid(),
    organization_id     BIGINT NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,

    plan_code           TEXT NOT NULL,
    -- What to restore, read at the moment the grant was made.
    previous_plan_code  TEXT,
    previous_version    INTEGER,
    -- The entitlement version this grant itself produced. Ending the grant
    -- restores the previous plan **only if the entitlement is still on this
    -- version** — because if anything has changed it since, that something is
    -- more current than a decision made weeks ago. Without this, a customer who
    -- bought a paid plan during a complimentary month would be silently
    -- downgraded to whatever they were on before it started.
    granted_version     INTEGER,

    reason              TEXT NOT NULL,
    granted_by          BIGINT NOT NULL REFERENCES app_users(id) ON DELETE RESTRICT,
    granted_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),

    -- Always set, and always bounded. Indefinite free access is not a thing
    -- this table can express: somebody would have to renew it, which is the
    -- point.
    expires_at          TIMESTAMPTZ NOT NULL,

    lapsed_at           TIMESTAMPTZ,
    revoked_at          TIMESTAMPTZ,
    revoked_by          BIGINT REFERENCES app_users(id) ON DELETE SET NULL,
    revoke_reason       TEXT,
    -- Whether the previous plan was actually put back, and if not, why not.
    -- 'restored', 'superseded' (something else set the entitlement since) or
    -- 'failed'. Recorded because "the grant ended" and "the customer went back
    -- to what they were paying for" are different facts.
    outcome             TEXT CONSTRAINT grant_outcome
                        CHECK (outcome IS NULL
                               OR outcome IN ('restored', 'superseded', 'failed')),
    outcome_detail      TEXT,

    CONSTRAINT grant_reason_said CHECK (length(btrim(reason)) >= 20),
    CONSTRAINT grant_bounded
        CHECK (expires_at > granted_at AND expires_at <= granted_at + INTERVAL '365 days'),
    -- It ended once, one way.
    CONSTRAINT grant_ended_once CHECK (lapsed_at IS NULL OR revoked_at IS NULL),
    -- Same shape as `refund_decision_complete`, and for the same reason: a
    -- revocation is proved by its timestamp, and `revoked_by` carries
    -- ON DELETE SET NULL. Written as an equality it made the reverser's
    -- account impossible to erase. A reverser implies a timestamp; a timestamp
    -- with no reverser means the account was erased afterwards, and who it was
    -- is in the audit chain.
    CONSTRAINT grant_revoke_complete CHECK (revoked_by IS NULL OR revoked_at IS NOT NULL)
);
CREATE UNIQUE INDEX IF NOT EXISTS complimentary_grants_uid_idx ON complimentary_grants (grant_uid);
-- One live grant per organization. Two overlapping grants would each claim to
-- know what to restore, and whichever ended second would put back the other's
-- free plan — quietly making free access permanent.
CREATE UNIQUE INDEX IF NOT EXISTS complimentary_grants_live_idx
    ON complimentary_grants (organization_id)
    WHERE lapsed_at IS NULL AND revoked_at IS NULL;
CREATE INDEX IF NOT EXISTS complimentary_grants_due_idx
    ON complimentary_grants (expires_at)
    WHERE lapsed_at IS NULL AND revoked_at IS NULL;

-- What a grant was for cannot change either: the plan, the organization and
-- what to restore are the decision.
CREATE OR REPLACE FUNCTION fn_complimentary_grants_frozen() RETURNS TRIGGER AS $fn$
BEGIN
    IF NEW.organization_id IS DISTINCT FROM OLD.organization_id
       OR NEW.plan_code IS DISTINCT FROM OLD.plan_code
       OR NEW.previous_plan_code IS DISTINCT FROM OLD.previous_plan_code
       OR NEW.granted_by IS DISTINCT FROM OLD.granted_by
       OR NEW.expires_at IS DISTINCT FROM OLD.expires_at THEN
        RAISE EXCEPTION 'what a complimentary grant covers cannot be changed after it is granted';
    END IF;
    RETURN NEW;
END;
$fn$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_complimentary_grants_frozen ON complimentary_grants;
CREATE TRIGGER trg_complimentary_grants_frozen
    BEFORE UPDATE ON complimentary_grants
    FOR EACH ROW EXECUTE FUNCTION fn_complimentary_grants_frozen();
