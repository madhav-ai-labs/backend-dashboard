-- Workspace calendar events + case annotations.
--
-- Both surfaces existed in the frontend with no storage behind them: calendar
-- events were a hardcoded array, and highlight/underline marks lived in an
-- in-memory Map that emptied on reload. This adds the two tables that let them
-- hold real data.
--
-- Idempotent: safe to run repeatedly.

-- ── Calendar events ────────────────────────────────────────────────────────
--
-- `matter_id` is nullable on purpose: firm-wide events (a court holiday, an
-- internal review) belong to no matter. It is ON DELETE SET NULL to match every
-- other workspace_* foreign key, so deleting a matter detaches its events
-- rather than destroying them.
CREATE TABLE IF NOT EXISTS workspace_events (
    id                  BIGSERIAL PRIMARY KEY,
    event_uid           UUID NOT NULL DEFAULT gen_random_uuid(),
    organization_id     BIGINT NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,
    matter_id           BIGINT REFERENCES workspace_matters(id) ON DELETE SET NULL,
    created_by_user_id  BIGINT REFERENCES app_users(id) ON DELETE SET NULL,

    title               TEXT NOT NULL,
    -- Enum key only. The colour and glyph for each type are a frontend concern
    -- (`EVENT_TYPES` in lib/workspace-calendar-data.ts) and must not be stored
    -- here, or the design language ends up split across two repos.
    event_type          TEXT NOT NULL DEFAULT 'task',
    status              TEXT NOT NULL DEFAULT 'scheduled',

    starts_at           TIMESTAMPTZ NOT NULL,
    ends_at             TIMESTAMPTZ,
    all_day             BOOLEAN NOT NULL DEFAULT FALSE,

    location            TEXT,
    -- user_uid strings; a plain array would need a join table for no benefit at
    -- this scale, and the frontend already models assignees as an id list.
    assignees           JSONB NOT NULL DEFAULT '[]'::jsonb,
    notes               TEXT,
    metadata            JSONB NOT NULL DEFAULT '{}'::jsonb,

    created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE UNIQUE INDEX IF NOT EXISTS workspace_events_uid_idx
    ON workspace_events (event_uid);
-- The calendar always queries "this org, this date window".
CREATE INDEX IF NOT EXISTS workspace_events_org_start_idx
    ON workspace_events (organization_id, starts_at);
CREATE INDEX IF NOT EXISTS workspace_events_matter_idx
    ON workspace_events (matter_id) WHERE matter_id IS NOT NULL;


-- ── Case annotations ───────────────────────────────────────────────────────
--
-- Two annotation models have to coexist and neither can replace the other:
--   pdf  -> normalised rects (0-1 of the page box), because a canvas has no
--           character offsets and marks must survive zoom/resize/DPR
--   text -> character offsets, because insight cards anchor evidence to
--           paragraph ids
-- They are stored as one tagged `payload` discriminated by `engine`, mirroring
-- the frontend's `StoredAnnotation` union exactly, so one endpoint serves both.
CREATE TABLE IF NOT EXISTS case_annotations (
    id                  BIGSERIAL PRIMARY KEY,
    annotation_uid      UUID NOT NULL DEFAULT gen_random_uuid(),
    organization_id     BIGINT NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,
    user_id             BIGINT REFERENCES app_users(id) ON DELETE SET NULL,

    -- Text, not a FK: the corpus lives in `legal_cases` but annotations must not
    -- break if a case row is re-ingested under a new id.
    case_uid            TEXT NOT NULL,
    engine              TEXT NOT NULL CHECK (engine IN ('pdf', 'text')),
    -- The client-generated id inside `payload`, lifted out so DELETE can target
    -- a single mark without parsing JSON.
    client_id           TEXT NOT NULL,
    payload             JSONB NOT NULL,

    created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE UNIQUE INDEX IF NOT EXISTS case_annotations_uid_idx
    ON case_annotations (annotation_uid);
-- Re-saving the same mark should update it, not duplicate it.
CREATE UNIQUE INDEX IF NOT EXISTS case_annotations_client_idx
    ON case_annotations (organization_id, case_uid, client_id);
CREATE INDEX IF NOT EXISTS case_annotations_case_idx
    ON case_annotations (organization_id, case_uid);
