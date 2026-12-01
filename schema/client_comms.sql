-- Client communication: telling a lawyer's client what changed on their matter.
--
-- The need: a court adjourns, the lawyer records the new date, and today the
-- client finds out by telephoning the office. These tables are what let the
-- product tell them instead — on email now, on the firm's own WhatsApp number
-- later (schema/client_comms_whatsapp.sql, not written yet).
--
-- Idempotent: safe to run repeatedly. Apply after authorization.sql (which
-- defines organizations, outbound_messages and fn_assert_same_org) and after
-- casespace.sql (which defines matter_entities). Without this file every
-- /client-comms route answers 503 client_comms_not_installed and nothing else
-- in the product changes.
--
--
-- ## Why a client is a new table and not a column
--
-- matter_entities already holds the people in a matter, including a `client`
-- role and a `contact JSONB` column. But that column is read by exactly two
-- pass-through call sites and no key is ever read out of it: there is no
-- validation, no normalisation, no verification and no consent. Sending a
-- legal communication to a free-text blob nobody parses is not something to
-- build on. So matter_clients holds a *validated, contactable* client and
-- points back at the entity row by entity_id when there is one.
--
-- The other candidate was resource_shares / external_identities, the existing
-- "send something to a non-user" path. It cannot carry this: a share is one
-- item, one email, one window of at most 30 days, inside a trial window that
-- an identity gets once ever — so the second update to the same client after
-- that window closes would be refused. A client relationship is not a share.
--
--
-- ## Four entities, kept distinct on purpose
--
--   notification_events      a fact that happened, recorded once
--   notification_deliveries  one row per recipient per channel
--   delivery_attempts        one row per attempt at a provider
--   outbound_messages        the existing email queue (extended at the end)
--
-- Collapsing these is tempting and wrong. An event has one truth; a delivery
-- has a recipient, a consent state and a channel; an attempt has a provider
-- response. A single table would have to hold "sent" for one reader and
-- "suppressed, no consent" for another, about the same fact.
--
--
-- ## What governs whether a client may be told
--
-- Classification, not ethical walls. ethical_wall_members.subject_type is
-- CHECK (subject_type IN ('user','team')) — the wall model has no vocabulary
-- for someone outside the firm, so it cannot answer the question. The matter's
-- own classification against the organization's ceiling can, and that is how
-- authz/external.py already decides what may be shared externally.
--
-- Note that matter_facts, matter_records and matter_entities carry no
-- classification of their own: they inherit the matter's. So a matter marked
-- privileged sends nothing, which is the right default.

-- ---------------------------------------------------------------------------
-- The client: who we are allowed to tell, and how to reach them
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS matter_clients (
    id                  BIGSERIAL PRIMARY KEY,
    client_uid          UUID NOT NULL DEFAULT gen_random_uuid() UNIQUE,

    organization_id     BIGINT NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,
    matter_id           BIGINT NOT NULL REFERENCES workspace_matters(id) ON DELETE CASCADE,
    -- The person row in the matter, when the lawyer has recorded one. Nullable
    -- because a contact can be added before the entity extraction has run.
    entity_id           BIGINT REFERENCES matter_entities(id) ON DELETE SET NULL,

    full_name           TEXT NOT NULL,
    -- Normalised by the application before it arrives here (auth.normalize_email,
    -- and E.164 for the phone). Stored normalised so a consent lookup and a send
    -- cannot disagree about who the recipient is.
    email_normalized    TEXT,
    phone_e164          TEXT,
    -- BCP 47. Drives template selection; en is the only one rendered today.
    preferred_language  TEXT NOT NULL DEFAULT 'en',

    status              TEXT NOT NULL DEFAULT 'active'
                        CHECK (status IN ('active', 'archived')),

    created_by_user_id  BIGINT REFERENCES app_users(id) ON DELETE SET NULL,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),

    -- A client with no way to reach them is a record, not a recipient. The
    -- application refuses one earlier with a readable message; this is the
    -- backstop, so no code path can create a contactless contact.
    CONSTRAINT matter_clients_reachable
        CHECK (email_normalized IS NOT NULL OR phone_e164 IS NOT NULL)
);

CREATE INDEX IF NOT EXISTS matter_clients_matter_idx
    ON matter_clients (matter_id, status);
CREATE INDEX IF NOT EXISTS matter_clients_org_idx
    ON matter_clients (organization_id, status);

-- ---------------------------------------------------------------------------
-- Consent: append-only, because a withdrawal is a fact of its own
-- ---------------------------------------------------------------------------
--
-- Nothing in this product recorded consent before. policy_acceptances is the
-- nearest thing and it is a different question: which version of which notice
-- an *account holder* accepted. A client is not an account holder.
--
-- Rows are never updated. Withdrawing writes a 'withdrawn' row, so the history
-- of what was permitted when a message was sent survives the withdrawal. The
-- current state is the newest row for (client, channel) — the view below.
CREATE TABLE IF NOT EXISTS client_consents (
    id                  BIGSERIAL PRIMARY KEY,
    organization_id     BIGINT NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,
    client_id           BIGINT NOT NULL REFERENCES matter_clients(id) ON DELETE CASCADE,

    channel             TEXT NOT NULL CHECK (channel IN ('email', 'whatsapp', 'sms')),
    -- What they agreed to be contacted about. Kept narrow deliberately:
    -- transactional case updates are not marketing and must not become it.
    purpose             TEXT NOT NULL DEFAULT 'case_updates'
                        CHECK (purpose IN ('case_updates')),
    state               TEXT NOT NULL CHECK (state IN ('granted', 'withdrawn')),

    -- How it was obtained, in the lawyer's words, and which published notice
    -- version was in force. Consent recorded against no notice is not consent,
    -- so the application refuses to grant while no notice is published.
    method              TEXT,
    notice_version      TEXT,
    evidence_ref        TEXT,

    recorded_by_user_id BIGINT REFERENCES app_users(id) ON DELETE SET NULL,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS client_consents_current_idx
    ON client_consents (client_id, channel, id DESC);

-- The newest row per (client, channel). What the gate reads at dispatch and
-- again at send, so a withdrawal mid-hold stops the message.
CREATE OR REPLACE VIEW v_client_consent_current AS
SELECT DISTINCT ON (client_id, channel)
       client_id, channel, state, purpose, notice_version, created_at, organization_id
  FROM client_consents
 ORDER BY client_id, channel, id DESC;

-- ---------------------------------------------------------------------------
-- The event: what happened, recorded once, in the caller's transaction
-- ---------------------------------------------------------------------------
--
-- Written by client_comms/events.py from the points that already write — the
-- next-hearing-date hook in casespace/facts.py and the adjournment path in
-- casespace/hearings.py. It is deliberately *not* read out of audit_events:
-- that stream is append-only and hash-chained with no observers, and it stores
-- which field changed and never the value, so a notifier would have to re-read
-- and re-authorize everything anyway.
CREATE TABLE IF NOT EXISTS notification_events (
    id                  BIGSERIAL PRIMARY KEY,
    event_uid           UUID NOT NULL DEFAULT gen_random_uuid() UNIQUE,

    organization_id     BIGINT NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,
    matter_id           BIGINT REFERENCES workspace_matters(id) ON DELETE CASCADE,

    -- A key from client_comms/catalog.py. Not constrained here: the catalog is
    -- the registry, and a CHECK would be a fifth place to edit when one is
    -- added. The catalog refuses an unknown key before the insert.
    event_type          TEXT NOT NULL,
    schema_version      INTEGER NOT NULL DEFAULT 1,

    actor_user_id       BIGINT REFERENCES app_users(id) ON DELETE SET NULL,

    -- The typed slots the templates render from. A closed set per event type,
    -- validated by the catalog. Never free text, never document contents.
    payload             JSONB NOT NULL DEFAULT '{}',

    -- The matter's classification at the moment the event happened. Snapshotted
    -- because the gate must judge the event as it was, and because a matter
    -- reclassified later must not retroactively authorise a message.
    classification      TEXT,

    occurred_at         TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    -- The cancellation window. The dispatcher ignores a row until now() passes
    -- this, which is what gives the lawyer time to catch a mistyped date.
    send_after          TIMESTAMPTZ NOT NULL DEFAULT NOW(),

    state               TEXT NOT NULL DEFAULT 'pending'
                        CHECK (state IN ('pending', 'awaiting_approval', 'dispatched',
                                         'cancelled', 'superseded', 'blocked')),
    -- Why a 'blocked' row was never dispatched, as a reason code and never as
    -- prose about the matter.
    blocked_reason      TEXT,

    -- Optimistic concurrency for edit/cancel against a dispatcher that may be
    -- claiming the row at the same moment.
    version             INTEGER NOT NULL DEFAULT 1,

    cancelled_by_user_id BIGINT REFERENCES app_users(id) ON DELETE SET NULL,
    cancelled_at        TIMESTAMPTZ,
    cancel_reason       TEXT,

    -- A correction after a message has gone out is a new event pointing at the
    -- old one. History is never rewritten: the client was told the first date,
    -- and that remains true.
    corrects_event_id   BIGINT REFERENCES notification_events(id) ON DELETE SET NULL,

    -- Makes emit() safe to repeat. The same logical change writes one event.
    idempotency_key     TEXT UNIQUE,

    approved_by_user_id BIGINT REFERENCES app_users(id) ON DELETE SET NULL,
    approved_at         TIMESTAMPTZ,

    created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    dispatched_at       TIMESTAMPTZ
);

-- The dispatcher's query: pending rows whose hold has expired.
CREATE INDEX IF NOT EXISTS notification_events_due_idx
    ON notification_events (send_after)
    WHERE state = 'pending';

CREATE INDEX IF NOT EXISTS notification_events_matter_idx
    ON notification_events (matter_id, occurred_at DESC);
CREATE INDEX IF NOT EXISTS notification_events_org_idx
    ON notification_events (organization_id, created_at DESC);

-- ---------------------------------------------------------------------------
-- The delivery: one row per recipient per channel
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS notification_deliveries (
    id                  BIGSERIAL PRIMARY KEY,
    delivery_uid        UUID NOT NULL DEFAULT gen_random_uuid() UNIQUE,

    organization_id     BIGINT NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,
    event_id            BIGINT NOT NULL REFERENCES notification_events(id) ON DELETE CASCADE,

    channel             TEXT NOT NULL
                        CHECK (channel IN ('in_app', 'email', 'whatsapp', 'sms')),

    -- Exactly one of these is set. A firm member is a user; a client is not,
    -- and never becomes one by being told something.
    recipient_kind      TEXT NOT NULL CHECK (recipient_kind IN ('user', 'client')),
    recipient_user_id   BIGINT REFERENCES app_users(id) ON DELETE CASCADE,
    client_id           BIGINT REFERENCES matter_clients(id) ON DELETE CASCADE,

    -- Which template rendered it, so a message can be explained a year later.
    template_key        TEXT,
    template_version    INTEGER,
    -- The slot values actually used. Minimised by the catalog, not the whole
    -- event payload.
    rendered_slots      JSONB NOT NULL DEFAULT '{}',

    state               TEXT NOT NULL DEFAULT 'scheduled'
                        CHECK (state IN ('scheduled', 'queued', 'processing', 'submitted',
                                         'delivered', 'read', 'failed', 'cancelled',
                                         'suppressed', 'expired')),
    -- Why nothing was sent, as a reason code: no_consent, classification,
    -- channel_not_configured, policy_disabled, over_limit, no_contact.
    suppression_reason  TEXT,
    -- Sanitised. A provider's prose never reaches this column.
    last_error_code     TEXT,

    attempts            INTEGER NOT NULL DEFAULT 0,
    available_at        TIMESTAMPTZ NOT NULL DEFAULT NOW(),

    -- The provider's own id, for reconciling an asynchronous receipt.
    provider_message_id TEXT,
    -- The email row this became, when the channel is email.
    outbound_message_id BIGINT REFERENCES outbound_messages(id) ON DELETE SET NULL,

    -- (event, recipient, channel) collapsed to one value, so two dispatcher
    -- passes cannot create two deliveries of the same logical message.
    idempotency_key     TEXT NOT NULL UNIQUE,

    created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    submitted_at        TIMESTAMPTZ,
    delivered_at        TIMESTAMPTZ,
    read_at             TIMESTAMPTZ,

    CONSTRAINT notification_deliveries_one_recipient CHECK (
        (recipient_kind = 'user'   AND recipient_user_id IS NOT NULL AND client_id IS NULL) OR
        (recipient_kind = 'client' AND client_id IS NOT NULL AND recipient_user_id IS NULL)
    )
);

CREATE INDEX IF NOT EXISTS notification_deliveries_event_idx
    ON notification_deliveries (event_id);
CREATE INDEX IF NOT EXISTS notification_deliveries_due_idx
    ON notification_deliveries (available_at)
    WHERE state IN ('scheduled', 'queued');
CREATE INDEX IF NOT EXISTS notification_deliveries_client_idx
    ON notification_deliveries (client_id, created_at DESC);
-- The usage count behind the client_messages_per_month plan limit.
CREATE INDEX IF NOT EXISTS notification_deliveries_metering_idx
    ON notification_deliveries (organization_id, created_at)
    WHERE recipient_kind = 'client';

-- ---------------------------------------------------------------------------
-- The attempt: what we asked a provider, and what it said
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS delivery_attempts (
    id                  BIGSERIAL PRIMARY KEY,
    organization_id     BIGINT NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,
    delivery_id         BIGINT NOT NULL REFERENCES notification_deliveries(id) ON DELETE CASCADE,

    attempt_number      INTEGER NOT NULL,
    provider            TEXT NOT NULL,
    -- transient | permanent | policy | config | ok
    result              TEXT NOT NULL,
    -- A code, never a provider sentence and never a message body.
    error_code          TEXT,
    provider_message_id TEXT,

    started_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    finished_at         TIMESTAMPTZ,
    next_attempt_at     TIMESTAMPTZ,

    UNIQUE (delivery_id, attempt_number)
);

CREATE INDEX IF NOT EXISTS delivery_attempts_delivery_idx
    ON delivery_attempts (delivery_id, attempt_number);

-- ---------------------------------------------------------------------------
-- Reminders: a durable instruction to re-evaluate and send at a time
-- ---------------------------------------------------------------------------
--
-- Separate from notification_events because a reminder is not a fact that
-- happened — it is an intention about the future, and it must be recalculated
-- when the hearing moves and cancelled when the hearing is cancelled.
CREATE TABLE IF NOT EXISTS notification_schedules (
    id                  BIGSERIAL PRIMARY KEY,
    schedule_uid        UUID NOT NULL DEFAULT gen_random_uuid() UNIQUE,

    organization_id     BIGINT NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,
    matter_id           BIGINT REFERENCES workspace_matters(id) ON DELETE CASCADE,

    event_type          TEXT NOT NULL,
    -- What the reminder is about, so a change to it can cancel the reminder.
    subject_type        TEXT,
    subject_uid         TEXT,

    -- Always UTC. The source zone is kept so a reminder reads correctly to a
    -- firm that does not live in Asia/Kolkata.
    due_at              TIMESTAMPTZ NOT NULL,
    source_timezone     TEXT NOT NULL DEFAULT 'Asia/Kolkata',
    -- Minutes before the subject's own time. Several per subject are allowed.
    offset_minutes      INTEGER NOT NULL DEFAULT 0,

    payload             JSONB NOT NULL DEFAULT '{}',

    state               TEXT NOT NULL DEFAULT 'pending'
                        CHECK (state IN ('pending', 'fired', 'cancelled', 'superseded')),

    -- (subject, offset, policy version) collapsed, so recalculating a hearing's
    -- reminders cannot double them.
    idempotency_key     TEXT NOT NULL UNIQUE,

    created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    fired_at            TIMESTAMPTZ
);

CREATE INDEX IF NOT EXISTS notification_schedules_due_idx
    ON notification_schedules (due_at)
    WHERE state = 'pending';
CREATE INDEX IF NOT EXISTS notification_schedules_subject_idx
    ON notification_schedules (subject_type, subject_uid, state);

-- ---------------------------------------------------------------------------
-- Tenant integrity: the same trigger authorization.sql installs on its own
-- matter-bearing tables. A row may not point at another organization's matter.
-- ---------------------------------------------------------------------------
DROP TRIGGER IF EXISTS trg_same_org ON matter_clients;
CREATE TRIGGER trg_same_org BEFORE INSERT OR UPDATE ON matter_clients
    FOR EACH ROW EXECUTE FUNCTION fn_assert_same_org('matter_id', 'workspace_matters');

DROP TRIGGER IF EXISTS trg_same_org ON notification_events;
CREATE TRIGGER trg_same_org BEFORE INSERT OR UPDATE ON notification_events
    FOR EACH ROW EXECUTE FUNCTION fn_assert_same_org('matter_id', 'workspace_matters');

DROP TRIGGER IF EXISTS trg_same_org ON notification_schedules;
CREATE TRIGGER trg_same_org BEFORE INSERT OR UPDATE ON notification_schedules
    FOR EACH ROW EXECUTE FUNCTION fn_assert_same_org('matter_id', 'workspace_matters');

DROP TRIGGER IF EXISTS trg_same_org ON client_consents;
CREATE TRIGGER trg_same_org BEFORE INSERT OR UPDATE ON client_consents
    FOR EACH ROW EXECUTE FUNCTION fn_assert_same_org('client_id', 'matter_clients');

DROP TRIGGER IF EXISTS trg_same_org ON notification_deliveries;
CREATE TRIGGER trg_same_org BEFORE INSERT OR UPDATE ON notification_deliveries
    FOR EACH ROW EXECUTE FUNCTION fn_assert_same_org('event_id', 'notification_events',
                                                     'client_id', 'matter_clients');

DROP TRIGGER IF EXISTS trg_same_org ON delivery_attempts;
CREATE TRIGGER trg_same_org BEFORE INSERT OR UPDATE ON delivery_attempts
    FOR EACH ROW EXECUTE FUNCTION fn_assert_same_org('delivery_id', 'notification_deliveries');

-- ---------------------------------------------------------------------------
-- Extensions to outbound_messages, which authorization.sql defines
-- ---------------------------------------------------------------------------
--
-- Three things the email queue did not have, and the reasons, in
-- messaging/outbox.py's own header:
--
--   available_at     a lease and a backoff. Without it a claimed row was
--                    invisible to nobody, and a failure retried immediately
--                    for ever.
--   idempotency_key  so queueing the same logical message twice writes once.
--   delivery_id      the notification_deliveries row this email belongs to, so
--                    a send can be traced back to the event that caused it.
--
-- The channel CHECK is widened to admit 'whatsapp'. No WhatsApp row is written
-- until schema/client_comms_whatsapp.sql and its adapter exist; widening it
-- here keeps that a code change rather than a second migration.
ALTER TABLE outbound_messages ADD COLUMN IF NOT EXISTS available_at TIMESTAMPTZ;
UPDATE outbound_messages SET available_at = COALESCE(created_at, NOW()) WHERE available_at IS NULL;
ALTER TABLE outbound_messages ALTER COLUMN available_at SET DEFAULT NOW();
ALTER TABLE outbound_messages ALTER COLUMN available_at SET NOT NULL;

ALTER TABLE outbound_messages ADD COLUMN IF NOT EXISTS idempotency_key TEXT;
ALTER TABLE outbound_messages ADD COLUMN IF NOT EXISTS delivery_id BIGINT;

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'outbound_messages_idempotency_key_key') THEN
        ALTER TABLE outbound_messages ADD CONSTRAINT outbound_messages_idempotency_key_key
            UNIQUE (idempotency_key);
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'outbound_messages_delivery_fk') THEN
        ALTER TABLE outbound_messages ADD CONSTRAINT outbound_messages_delivery_fk
            FOREIGN KEY (delivery_id) REFERENCES notification_deliveries(id) ON DELETE SET NULL;
    END IF;
    -- Widen the channel vocabulary in place.
    ALTER TABLE outbound_messages DROP CONSTRAINT IF EXISTS outbound_messages_channel_check;
    ALTER TABLE outbound_messages ADD CONSTRAINT outbound_messages_channel_check
        CHECK (channel IN ('email', 'whatsapp'));
END $$;

-- The sender claims on (status, channel, available_at); the old index was on
-- (status, created_at) and no longer matches the predicate.
CREATE INDEX IF NOT EXISTS idx_outbound_messages_due
    ON outbound_messages (status, channel, available_at);

-- ---------------------------------------------------------------------------
-- Extensions to notifications, which schema/notifications.sql defines
-- ---------------------------------------------------------------------------
--
-- The product specification asks the feed for a category, a priority, an
-- action-required state and archiving. All additive; every existing row keeps
-- working, and `type` is untouched because 'hearing' and 'case-update' already
-- exist in its CHECK and this change needs no new value. (That CHECK is
-- coupled in four places — notifications/service.py, two constraints in
-- notifications.sql, and the frontend's NOTIFICATION_TYPES — so not widening
-- it is a feature.)
ALTER TABLE notifications ADD COLUMN IF NOT EXISTS category TEXT;
ALTER TABLE notifications ADD COLUMN IF NOT EXISTS priority TEXT;
ALTER TABLE notifications ADD COLUMN IF NOT EXISTS action_required BOOLEAN NOT NULL DEFAULT FALSE;
ALTER TABLE notifications ADD COLUMN IF NOT EXISTS action_state TEXT;
ALTER TABLE notifications ADD COLUMN IF NOT EXISTS archived_at TIMESTAMPTZ;
ALTER TABLE notifications ADD COLUMN IF NOT EXISTS event_id BIGINT;

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'notifications_event_fk') THEN
        ALTER TABLE notifications ADD CONSTRAINT notifications_event_fk
            FOREIGN KEY (event_id) REFERENCES notification_events(id) ON DELETE SET NULL;
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'notifications_priority_check') THEN
        ALTER TABLE notifications ADD CONSTRAINT notifications_priority_check
            CHECK (priority IS NULL OR priority IN ('low', 'normal', 'high', 'critical'));
    END IF;
END $$;

-- The feed excludes archived rows, so the partial index matches the predicate.
CREATE INDEX IF NOT EXISTS notifications_active_feed_idx
    ON notifications (user_id, created_at DESC)
    WHERE archived_at IS NULL;

-- "What needs me?" — the action-required filter in the notification centre.
CREATE INDEX IF NOT EXISTS notifications_action_idx
    ON notifications (user_id)
    WHERE action_required AND archived_at IS NULL;
