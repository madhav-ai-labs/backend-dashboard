-- ---------------------------------------------------------------------------
-- Telling customers something, and being able to prove what was sent.
--
-- Apply with the other files in this folder. Re-runnable.
--
-- Depends on: `organizations`, `app_users`, `organization_members`,
-- `outbound_messages` and `notifications`, all of which exist already. This
-- file adds no channel of its own.
-- ---------------------------------------------------------------------------
--
-- WHAT THIS CAN PROVE, AND WHAT IT CANNOT.
--
-- `messaging/outbox.py` is SMTP. There are no provider callbacks, and
-- `outbound_messages.status` is `CHECK (status IN ('queued','sent','failed'))`
-- -- the database already refuses to hold anything else. So this system can
-- truthfully say a message was queued, that the server accepted it, or that
-- sending failed and why.
--
-- It cannot say `delivered`, `bounced`, `complained`, `opened` or `clicked`.
-- Those are facts a sending provider reports and this deployment has no
-- provider that reports them. There is no column for them here, because a
-- column that could only ever hold a guess is worse than no column: somebody
-- would eventually read it as a number.
--
-- THE AUDIENCE IS CHOSEN FROM PLATFORM FACTS ONLY.
--
-- An audience is an organization, a sector, an organization type, a role or a
-- plan. Every one of those lives beside the tenant, not inside it. Nothing
-- here can select recipients by what a firm has in its matters, and
-- `scratchpad/authz_leakage_check.py` holds the whole `/platform` surface to
-- that.

-- ---------------------------------------------------------------------------
-- The announcement
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS announcements (
    id               BIGSERIAL PRIMARY KEY,
    announcement_uid UUID NOT NULL DEFAULT gen_random_uuid(),

    title            TEXT NOT NULL,
    body             TEXT NOT NULL,

    -- Which platform fact picks the recipients, and its value. Resolved into
    -- `announcement_recipients` when the announcement is sent, so the list is
    -- what was actually sent to rather than a query re-run later against
    -- different data.
    audience_kind    TEXT NOT NULL
                     CONSTRAINT announcement_audience_kind
                     CHECK (audience_kind IN ('everyone', 'organization', 'sector',
                                              'org_type', 'role', 'plan')),
    audience_value   TEXT,

    -- Both channels already exist. `in_app` writes a `notifications` row;
    -- `email` queues an `outbound_messages` row.
    send_in_app      BOOLEAN NOT NULL DEFAULT TRUE,
    send_email       BOOLEAN NOT NULL DEFAULT FALSE,

    state            TEXT NOT NULL DEFAULT 'draft'
                     CONSTRAINT announcement_state
                     CHECK (state IN ('draft', 'scheduled', 'sending', 'sent',
                                      'cancelled', 'failed')),

    scheduled_at     TIMESTAMPTZ,
    sending_at       TIMESTAMPTZ,
    sent_at          TIMESTAMPTZ,

    -- How many recipients the audience resolved to at send time. Kept because
    -- an account erased afterwards must not change the record of how many
    -- people were written to.
    recipient_count  INTEGER,

    -- The approval that let a broad audience go out, where one was needed.
    approval_uid     TEXT,

    created_by       BIGINT REFERENCES app_users(id) ON DELETE SET NULL,
    cancelled_by     BIGINT REFERENCES app_users(id) ON DELETE SET NULL,
    cancel_reason    TEXT,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),

    CONSTRAINT announcement_has_a_title CHECK (length(btrim(title)) >= 4),
    CONSTRAINT announcement_has_a_body CHECK (length(btrim(body)) >= 10),
    -- `everyone` is the only audience that takes no value, and every other
    -- kind is meaningless without one.
    CONSTRAINT announcement_audience_value_matches_kind
        CHECK ((audience_kind = 'everyone') = (audience_value IS NULL)),
    -- A message with no channel is not a message.
    CONSTRAINT announcement_has_a_channel CHECK (send_in_app OR send_email),
    CONSTRAINT announcement_sent_is_timed
        CHECK ((state = 'sent') = (sent_at IS NOT NULL)),
    CONSTRAINT announcement_scheduled_has_a_time
        CHECK (state <> 'scheduled' OR scheduled_at IS NOT NULL),
    CONSTRAINT announcement_cancel_is_reasoned
        CHECK (state <> 'cancelled' OR length(btrim(COALESCE(cancel_reason, ''))) >= 10)
);
CREATE UNIQUE INDEX IF NOT EXISTS announcements_uid_idx ON announcements (announcement_uid);
CREATE INDEX IF NOT EXISTS announcements_state_idx ON announcements (state, created_at DESC);
CREATE INDEX IF NOT EXISTS announcements_due_idx
    ON announcements (scheduled_at) WHERE state = 'scheduled';

-- Once it has gone out, what it said is not editable. Before that it is a
-- draft and may be rewritten freely.
CREATE OR REPLACE FUNCTION fn_announcements_sent_is_final() RETURNS TRIGGER AS $fn$
BEGIN
    IF OLD.state IN ('sent', 'sending')
       AND (NEW.title IS DISTINCT FROM OLD.title
            OR NEW.body IS DISTINCT FROM OLD.body
            OR NEW.audience_kind IS DISTINCT FROM OLD.audience_kind
            OR NEW.audience_value IS DISTINCT FROM OLD.audience_value
            OR NEW.send_in_app IS DISTINCT FROM OLD.send_in_app
            OR NEW.send_email IS DISTINCT FROM OLD.send_email
            OR NEW.recipient_count IS DISTINCT FROM OLD.recipient_count) THEN
        RAISE EXCEPTION 'what an announcement said cannot be changed once it has gone out';
    END IF;
    RETURN NEW;
END;
$fn$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_announcements_sent_is_final ON announcements;
CREATE TRIGGER trg_announcements_sent_is_final
    BEFORE UPDATE ON announcements
    FOR EACH ROW EXECUTE FUNCTION fn_announcements_sent_is_final();

-- ---------------------------------------------------------------------------
-- Who it went to, and what happened
-- ---------------------------------------------------------------------------
-- One row per recipient per channel. This is the delivery evidence, and its
-- states are exactly the ones the channel can report.
--
-- `email` is snapshotted rather than read back through `user_id`, because an
-- account erased later must not erase the record that a message was sent to
-- it. `user_id` carries `ON DELETE SET NULL` and the trigger below allows that
-- one update and nothing else -- the trap found by auditing the earlier
-- stages, where a trigger refusing every UPDATE made the key unable to fire
-- and the account impossible to delete.
CREATE TABLE IF NOT EXISTS announcement_recipients (
    id               BIGSERIAL PRIMARY KEY,
    announcement_id  BIGINT NOT NULL REFERENCES announcements(id) ON DELETE CASCADE,

    user_id          BIGINT REFERENCES app_users(id) ON DELETE SET NULL,
    organization_id  BIGINT REFERENCES organizations(id) ON DELETE SET NULL,
    -- The address it was sent to, as it was then.
    email            TEXT,

    channel          TEXT NOT NULL
                     CONSTRAINT announcement_recipient_channel
                     CHECK (channel IN ('in_app', 'email')),

    -- `queued` and `failed` apply to both channels. `sent` means the in-app
    -- row was written, or the mail server accepted the message. Nothing
    -- further is knowable from either channel, which is why nothing further
    -- is listed.
    state            TEXT NOT NULL DEFAULT 'queued'
                     CONSTRAINT announcement_recipient_state
                     CHECK (state IN ('queued', 'sent', 'failed')),
    failure_reason   TEXT,

    -- What proves it: the outbound message, or the in-app notification.
    message_uid      TEXT,
    notification_id  BIGINT,

    created_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    settled_at       TIMESTAMPTZ,

    CONSTRAINT announcement_recipient_failure_is_explained
        CHECK (state <> 'failed' OR length(btrim(COALESCE(failure_reason, ''))) >= 3)
);
CREATE INDEX IF NOT EXISTS announcement_recipients_idx
    ON announcement_recipients (announcement_id, channel, state);
CREATE INDEX IF NOT EXISTS announcement_recipients_user_idx
    ON announcement_recipients (user_id);
-- One row per person per channel per announcement: re-running a send must not
-- write to anybody twice.
CREATE UNIQUE INDEX IF NOT EXISTS announcement_recipients_once_idx
    ON announcement_recipients (announcement_id, channel, user_id)
    WHERE user_id IS NOT NULL;

CREATE OR REPLACE FUNCTION fn_announcement_recipients_frozen() RETURNS TRIGGER AS $fn$
BEGIN
    -- Who was written to, on which channel, at which address, is the evidence.
    -- Only the outcome may move.
    IF NEW.announcement_id IS DISTINCT FROM OLD.announcement_id
       OR NEW.channel IS DISTINCT FROM OLD.channel
       OR NEW.email IS DISTINCT FROM OLD.email
       OR NEW.created_at IS DISTINCT FROM OLD.created_at THEN
        RAISE EXCEPTION 'who an announcement went to is not editable';
    END IF;
    -- `user_id` may go to NULL and nowhere else: that is the foreign key
    -- releasing an erased account, not a rewrite.
    IF NEW.user_id IS DISTINCT FROM OLD.user_id AND NEW.user_id IS NOT NULL THEN
        RAISE EXCEPTION 'who an announcement went to is not editable';
    END IF;
    RETURN NEW;
END;
$fn$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_announcement_recipients_frozen ON announcement_recipients;
CREATE TRIGGER trg_announcement_recipients_frozen
    BEFORE UPDATE ON announcement_recipients
    FOR EACH ROW EXECUTE FUNCTION fn_announcement_recipients_frozen();

-- ---------------------------------------------------------------------------
-- Reusable text, versioned
-- ---------------------------------------------------------------------------
-- Staff-authored text for announcements. **Not** the transactional mail: an
-- invitation, a verification code and a security notice are composed in code
-- (`notifications/security.py::KINDS` and the callers of `outbox.queue`), and
-- the Command Center shows that text as a read-only catalogue. Making it
-- editable would put the wording of a security notice, and the correctness of
-- a sign-in flow, behind a text box.
--
-- Placeholders are a fixed list, checked in `comms/templates.py` when a
-- version is saved. A template is filled by name substitution and nothing is
-- evaluated, so a template cannot become a small language.
CREATE TABLE IF NOT EXISTS message_templates (
    id               BIGSERIAL PRIMARY KEY,
    template_uid     UUID NOT NULL DEFAULT gen_random_uuid(),
    key              TEXT NOT NULL,
    name             TEXT NOT NULL,
    description      TEXT,
    state            TEXT NOT NULL DEFAULT 'active'
                     CONSTRAINT message_template_state
                     CHECK (state IN ('active', 'retired')),
    current_version  INTEGER NOT NULL DEFAULT 0,
    created_by       BIGINT REFERENCES app_users(id) ON DELETE SET NULL,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),

    CONSTRAINT message_template_key_shape CHECK (key ~ '^[a-z][a-z0-9_]{2,47}$')
);
CREATE UNIQUE INDEX IF NOT EXISTS message_templates_key_idx ON message_templates (key);
CREATE UNIQUE INDEX IF NOT EXISTS message_templates_uid_idx ON message_templates (template_uid);

-- Every version kept, so "what did we tell people in March" has an answer.
CREATE TABLE IF NOT EXISTS message_template_versions (
    id               BIGSERIAL PRIMARY KEY,
    template_id      BIGINT NOT NULL REFERENCES message_templates(id) ON DELETE CASCADE,
    version          INTEGER NOT NULL,
    subject          TEXT NOT NULL,
    body             TEXT NOT NULL,
    reason           TEXT,
    changed_by       BIGINT REFERENCES app_users(id) ON DELETE SET NULL,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),

    CONSTRAINT message_template_version_positive CHECK (version >= 1),
    CONSTRAINT message_template_version_has_text
        CHECK (length(btrim(subject)) >= 3 AND length(btrim(body)) >= 10)
);
CREATE UNIQUE INDEX IF NOT EXISTS message_template_versions_idx
    ON message_template_versions (template_id, version);

-- Append-only, with the one exception the foreign key needs.
CREATE OR REPLACE FUNCTION fn_message_template_versions_immutable() RETURNS TRIGGER AS $fn$
BEGIN
    IF TG_OP = 'UPDATE' THEN
        IF OLD.changed_by IS NOT NULL AND NEW.changed_by IS NULL
           AND to_jsonb(NEW) - 'changed_by' = to_jsonb(OLD) - 'changed_by' THEN
            RETURN NEW;
        END IF;
        RAISE EXCEPTION 'a template version is a record of what was said, not a draft';
    END IF;
    IF EXISTS (SELECT 1 FROM message_templates WHERE id = OLD.template_id) THEN
        RAISE EXCEPTION 'a version cannot be removed while its template exists';
    END IF;
    RETURN OLD;
END;
$fn$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_message_template_versions_immutable ON message_template_versions;
CREATE TRIGGER trg_message_template_versions_immutable
    BEFORE UPDATE OR DELETE ON message_template_versions
    FOR EACH ROW EXECUTE FUNCTION fn_message_template_versions_immutable();

-- How broad an audience may be before a second person has to agree. A mass
-- message is irreversible and is read as the company speaking, so the default
-- is deliberately low rather than absent.
INSERT INTO platform_settings (key, value) VALUES
    ('comms.approval_recipient_threshold', '250'::jsonb)
ON CONFLICT (key) DO NOTHING;
