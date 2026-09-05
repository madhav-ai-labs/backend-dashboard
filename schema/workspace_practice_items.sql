-- Practice-level Tasks and Notes — the Private Workspace's own worklist.
--
-- Tasks and notes used to exist only inside `workspace_matters.metadata`, which
-- made "a task" and "a task belonging to a case" the same thing. The WORKSPACE
-- screens could therefore only ever be a view over case data: you could not
-- write down "renew the bar council registration" without first inventing a
-- matter to hang it on.
--
-- These items belong to the practice. There is deliberately NO `matter_id`
-- column — that is the whole separation, and it means deleting a matter cannot
-- touch them.
--
-- Idempotent: safe to run repeatedly.

CREATE TABLE IF NOT EXISTS workspace_practice_items (
    id                  BIGSERIAL PRIMARY KEY,
    organization_id     BIGINT NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,
    created_by_user_id  BIGINT REFERENCES app_users(id) ON DELETE SET NULL,

    -- The same section vocabulary `workspaces/worklist.py` already validates, so
    -- one `validate_item` serves both stores and their shapes cannot drift.
    section             TEXT NOT NULL CHECK (section IN ('tasks', 'notes')),
    -- The client-generated id (`newId()` in lib/matter-worklist-data.ts), lifted
    -- out of the payload so an item can be addressed without parsing JSON.
    item_id             TEXT NOT NULL,

    -- Only the three fields we filter, order and count on are lifted into
    -- columns. Everything else stays in `payload`, which keeps the item's shape
    -- owned by the frontend — the same rule `case_annotations` follows.
    done                BOOLEAN NOT NULL DEFAULT FALSE,
    pinned              BOOLEAN NOT NULL DEFAULT FALSE,
    -- The mirrored `workspace_events` row, when the item is synced to the
    -- calendar. Not a foreign key: deleting the event must not delete the task.
    event_uid           UUID,

    -- The frontend's MatterTask / MatterNote object, verbatim.
    payload             JSONB NOT NULL,

    created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- Re-saving the same item updates it rather than duplicating it. This is what
-- makes the upsert a single atomic statement, with no read-modify-write.
CREATE UNIQUE INDEX IF NOT EXISTS workspace_practice_items_item_idx
    ON workspace_practice_items (organization_id, section, item_id);

-- The list query is always "this org, this section", ordered for the screen.
CREATE INDEX IF NOT EXISTS workspace_practice_items_list_idx
    ON workspace_practice_items (organization_id, section, pinned DESC, updated_at DESC);

-- Open-task counts drive a nav badge, so they run on every workspace page.
CREATE INDEX IF NOT EXISTS workspace_practice_items_open_idx
    ON workspace_practice_items (organization_id, section, done);
