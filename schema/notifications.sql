-- In-app notifications — the bell, its unread dot, and /notifications.
--
-- The feed was eight hardcoded fixtures in lib/notifications-data.ts, with read
-- state kept per-device in localStorage. That made the bell decorative: it
-- could never tell you a hearing had been listed, and "mark all read" on your
-- laptop meant nothing on your phone.
--
-- Rows are written by producers at the points that already write — an event is
-- created, a document finishes uploading, a matter is added — via
-- `notifications.service.notify()`, which is best-effort and never raises. A
-- notification failing is not a reason for an upload to fail; that is the same
-- rule `services/audit.py` already follows.
--
-- IMPORTANT: `type` is an enum KEY and nothing more. The label, icon and colour
-- for each type live in the frontend (`NOTIFICATION_TYPES`), and so does the
-- derivation of the "2h ago" string and the Today/Yesterday/Earlier grouping,
-- which are computed from `created_at`. The backend carries no presentation
-- vocabulary — collapsing frontend variety into stored values is how five
-- previous display bugs happened.
--
-- Idempotent: safe to run repeatedly.

CREATE TABLE IF NOT EXISTS notifications (
    id                  BIGSERIAL PRIMARY KEY,
    notification_uid    UUID NOT NULL DEFAULT gen_random_uuid(),

    organization_id     BIGINT NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,
    -- Whose bell this rings. NULL would mean "everyone in the org"; we do not
    -- write those yet, but the column allows it without a migration.
    user_id             BIGINT REFERENCES app_users(id) ON DELETE CASCADE,

    -- One of the keys in NOTIFICATION_TYPES. Checked here so a producer typo
    -- surfaces as a failed insert rather than an untinted row on the screen;
    -- scratchpad/contract-check.mjs guards the same list from the other side.
    type                TEXT NOT NULL CHECK (type IN (
                            'hearing', 'deadline', 'case-update',
                            'mention', 'document', 'system',
                            -- Security and billing notices (notifications/security.py).
                            -- They carry a kind, an actor's display name and a
                            -- link, and never a matter or client name.
                            'security', 'billing')),

    title               TEXT NOT NULL,
    body                TEXT NOT NULL DEFAULT '',
    -- Where the row navigates, if anywhere. A frontend route, chosen by the
    -- producer because only it knows what the notification is about.
    href                TEXT,

    -- What this notification is about, so a future "open the thing" can resolve
    -- it and so a producer can avoid announcing the same event twice.
    entity_type         TEXT,
    entity_uid          TEXT,

    read_at             TIMESTAMPTZ,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE UNIQUE INDEX IF NOT EXISTS notifications_uid_idx
    ON notifications (notification_uid);

-- The feed: this user's notifications, newest first.
CREATE INDEX IF NOT EXISTS notifications_feed_idx
    ON notifications (user_id, created_at DESC);

-- The bell's unread count runs on every page load, so it gets a partial index
-- and stays a cheap scalar read rather than a count over the whole feed.
CREATE INDEX IF NOT EXISTS notifications_unread_idx
    ON notifications (user_id) WHERE read_at IS NULL;

-- Lets a producer ask "have I already announced this?" without a scan.
CREATE INDEX IF NOT EXISTS notifications_entity_idx
    ON notifications (organization_id, entity_type, entity_uid);

-- Per-viewer read state for broadcast rows.
--
-- `notifications.read_at` works for a row addressed to one person, but a
-- broadcast (`user_id IS NULL`) is shown to everyone in the organization, so
-- one person pressing "mark read" used to mark it read for the whole firm.
-- A broadcast's read state therefore lives here, one row per viewer, and
-- `notifications.read_at` stays the state of a personally addressed row.
CREATE TABLE IF NOT EXISTS notification_reads (
    notification_id  BIGINT NOT NULL REFERENCES notifications(id) ON DELETE CASCADE,
    user_id          BIGINT NOT NULL REFERENCES app_users(id) ON DELETE CASCADE,
    read_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (notification_id, user_id)
);

-- "Which of these has this viewer read?" on every feed page and badge read.
CREATE INDEX IF NOT EXISTS notification_reads_user_idx
    ON notification_reads (user_id, notification_id);


-- Existing databases: widen the constraint in place.
DO $$
BEGIN
    ALTER TABLE notifications DROP CONSTRAINT IF EXISTS notifications_type_check;
    ALTER TABLE notifications ADD CONSTRAINT notifications_type_check
        CHECK (type IN ('hearing', 'deadline', 'case-update', 'mention', 'document', 'system',
                        'security', 'billing'));
END $$;
