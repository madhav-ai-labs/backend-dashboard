-- CaseSpace research: research done inside one matter.
--
-- Apply after casespace.sql. Additive and re-runnable (CREATE ... IF NOT
-- EXISTS). Nothing here alters the corpus schema or any existing table.
--
-- Every `matter_research_*` row belongs to one matter and is read only through
-- that matter's authorization (Backend/casespace/research/). The existing
-- Research Mode stores nothing here and reads nothing from here.
--
-- `authority_treatments` is different in kind: it is about public judgments,
-- not about any matter. It records how one judgment in the corpus speaks of
-- another, as worked out from the citing paragraph, with that paragraph kept
-- beside it. It is derived, says so, and is never written into the corpus.

-- ---------------------------------------------------------------------------
-- Research questions
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS matter_research_questions (
    id                    BIGSERIAL PRIMARY KEY,
    question_uid          UUID NOT NULL DEFAULT gen_random_uuid() UNIQUE,
    organization_id       BIGINT NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,
    matter_id             BIGINT NOT NULL REFERENCES workspace_matters(id) ON DELETE CASCADE,
    question              TEXT NOT NULL,
    normalized_question   TEXT NOT NULL,
    status                TEXT NOT NULL DEFAULT 'open'
                          CHECK (status IN ('open', 'researching', 'review_needed', 'sufficient_for_now',
                                            'resolved', 'archived')),
    priority              TEXT NOT NULL DEFAULT 'normal' CHECK (priority IN ('low', 'normal', 'high')),
    -- A lawyer wrote it, or Madhav suggested it from something in the matter
    -- (a hearing note, a potential contradiction) and a lawyer accepted it.
    origin                TEXT NOT NULL DEFAULT 'user' CHECK (origin IN ('user', 'suggested')),
    -- What in the matter it was asked about, when it was asked from something.
    source_type           TEXT,
    source_uid            TEXT,
    source_label          TEXT,
    -- The research position. Provisional until a lawyer adopts it; adopted, it
    -- is that lawyer's note. Never an AI declaration.
    conclusion            TEXT,
    conclusion_status     TEXT NOT NULL DEFAULT 'none'
                          CHECK (conclusion_status IN ('none', 'provisional', 'user_confirmed')),
    conclusion_by_user_id BIGINT REFERENCES app_users(id) ON DELETE SET NULL,
    conclusion_at         TIMESTAMPTZ,
    unresolved            JSONB NOT NULL DEFAULT '[]'::jsonb,
    notes                 TEXT,
    -- What the lawyer says they have checked themselves, beside what the runs show.
    checked               JSONB NOT NULL DEFAULT '{}'::jsonb,
    version               INTEGER NOT NULL DEFAULT 1,
    created_by_user_id    BIGINT REFERENCES app_users(id) ON DELETE SET NULL,
    updated_by_user_id    BIGINT REFERENCES app_users(id) ON DELETE SET NULL,
    created_at            TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at            TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    last_researched_at    TIMESTAMPTZ
);

CREATE INDEX IF NOT EXISTS matter_research_questions_list_idx
    ON matter_research_questions (matter_id, status, updated_at DESC);

CREATE TABLE IF NOT EXISTS matter_research_question_versions (
    id                    BIGSERIAL PRIMARY KEY,
    question_id           BIGINT NOT NULL REFERENCES matter_research_questions(id) ON DELETE CASCADE,
    version               INTEGER NOT NULL,
    question              TEXT NOT NULL,
    status                TEXT NOT NULL,
    conclusion            TEXT,
    conclusion_status     TEXT NOT NULL,
    unresolved            JSONB NOT NULL DEFAULT '[]'::jsonb,
    notes                 TEXT,
    changed_by_user_id    BIGINT REFERENCES app_users(id) ON DELETE SET NULL,
    changed_at            TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    change_note           TEXT,
    UNIQUE (question_id, version)
);

-- ---------------------------------------------------------------------------
-- Research runs: one search, one position, one deep-research job
-- ---------------------------------------------------------------------------
-- A run keeps what makes it reproducible: the question as asked, the plan it
-- was turned into, the scope, the version of the ranking, the model if one was
-- used, the ids of what was retrieved, and which parts could not be completed.
CREATE TABLE IF NOT EXISTS matter_research_runs (
    id                    BIGSERIAL PRIMARY KEY,
    run_uid               UUID NOT NULL DEFAULT gen_random_uuid() UNIQUE,
    organization_id       BIGINT NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,
    matter_id             BIGINT NOT NULL REFERENCES workspace_matters(id) ON DELETE CASCADE,
    question_id           BIGINT REFERENCES matter_research_questions(id) ON DELETE SET NULL,
    kind                  TEXT NOT NULL
                          CHECK (kind IN ('search', 'position', 'deep', 'similar', 'contrary', 'treatment',
                                          'network', 'compare', 'provision', 'judicial', 'monitor')),
    query                 TEXT,
    plan                  JSONB NOT NULL DEFAULT '{}'::jsonb,
    scope                 JSONB NOT NULL DEFAULT '{}'::jsonb,
    coverage              JSONB NOT NULL DEFAULT '{}'::jsonb,
    ranking_version       TEXT,
    model_name            TEXT,
    prompt_version        TEXT,
    result_ids            JSONB NOT NULL DEFAULT '[]'::jsonb,
    result                JSONB NOT NULL DEFAULT '{}'::jsonb,
    incomplete            JSONB NOT NULL DEFAULT '[]'::jsonb,
    status                TEXT NOT NULL DEFAULT 'complete'
                          CHECK (status IN ('running', 'complete', 'partial', 'failed', 'cancelled')),
    job_uid               TEXT,
    created_by_user_id    BIGINT REFERENCES app_users(id) ON DELETE SET NULL,
    created_at            TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    finished_at           TIMESTAMPTZ
);

CREATE INDEX IF NOT EXISTS matter_research_runs_list_idx
    ON matter_research_runs (matter_id, created_at DESC);
CREATE INDEX IF NOT EXISTS matter_research_runs_question_idx
    ON matter_research_runs (question_id, created_at DESC) WHERE question_id IS NOT NULL;

-- ---------------------------------------------------------------------------
-- Saved research: an authority, a passage, a search, a report, a comparison, a note
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS matter_research_items (
    id                    BIGSERIAL PRIMARY KEY,
    item_uid              UUID NOT NULL DEFAULT gen_random_uuid() UNIQUE,
    organization_id       BIGINT NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,
    matter_id             BIGINT NOT NULL REFERENCES workspace_matters(id) ON DELETE CASCADE,
    question_id           BIGINT REFERENCES matter_research_questions(id) ON DELETE SET NULL,
    run_id                BIGINT REFERENCES matter_research_runs(id) ON DELETE SET NULL,
    kind                  TEXT NOT NULL
                          CHECK (kind IN ('authority', 'passage', 'search', 'report', 'comparison', 'note')),
    title                 TEXT NOT NULL,
    -- The judgment in the corpus, when it is one. Its text is never copied
    -- here beyond the passage a lawyer chose to keep.
    case_uid              TEXT,
    citation              TEXT,
    court                 TEXT,
    decision_year         INTEGER,
    paragraph_number      INTEGER,
    page_number           INTEGER,
    passage               TEXT,
    proposition           TEXT,
    note                  TEXT,
    stance                TEXT NOT NULL DEFAULT 'unassessed'
                          CHECK (stance IN ('supporting', 'opposing', 'neutral', 'unassessed')),
    tags                  TEXT[] NOT NULL DEFAULT '{}',
    state                 TEXT NOT NULL DEFAULT 'saved' CHECK (state IN ('saved', 'rejected', 'archived')),
    rejection_reason      TEXT,
    -- How it was found and what was verified about it, at the time.
    provenance            JSONB NOT NULL DEFAULT '{}'::jsonb,
    verification          JSONB NOT NULL DEFAULT '{}'::jsonb,
    data                  JSONB NOT NULL DEFAULT '{}'::jsonb,
    -- A note is its author's until they share it with the matter's team.
    visibility            TEXT NOT NULL DEFAULT 'matter' CHECK (visibility IN ('private', 'matter')),
    created_by_user_id    BIGINT REFERENCES app_users(id) ON DELETE SET NULL,
    updated_by_user_id    BIGINT REFERENCES app_users(id) ON DELETE SET NULL,
    created_at            TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at            TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS matter_research_items_list_idx
    ON matter_research_items (matter_id, kind, state, updated_at DESC);
CREATE INDEX IF NOT EXISTS matter_research_items_case_idx
    ON matter_research_items (matter_id, case_uid) WHERE case_uid IS NOT NULL;

-- ---------------------------------------------------------------------------
-- Collections
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS matter_research_collections (
    id                    BIGSERIAL PRIMARY KEY,
    collection_uid        UUID NOT NULL DEFAULT gen_random_uuid() UNIQUE,
    organization_id       BIGINT NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,
    matter_id             BIGINT NOT NULL REFERENCES workspace_matters(id) ON DELETE CASCADE,
    name                  TEXT NOT NULL,
    description           TEXT,
    state                 TEXT NOT NULL DEFAULT 'active' CHECK (state IN ('active', 'archived')),
    created_by_user_id    BIGINT REFERENCES app_users(id) ON DELETE SET NULL,
    created_at            TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at            TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS matter_research_collections_list_idx
    ON matter_research_collections (matter_id, state, updated_at DESC);

-- Removing a collection removes these rows and nothing else: the saved items
-- stay saved, and the judgments were never the collection's.
CREATE TABLE IF NOT EXISTS matter_research_collection_items (
    collection_id         BIGINT NOT NULL REFERENCES matter_research_collections(id) ON DELETE CASCADE,
    item_id               BIGINT NOT NULL REFERENCES matter_research_items(id) ON DELETE CASCADE,
    position              INTEGER NOT NULL DEFAULT 0,
    added_by_user_id      BIGINT REFERENCES app_users(id) ON DELETE SET NULL,
    added_at              TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (collection_id, item_id)
);

-- ---------------------------------------------------------------------------
-- The research trail
-- ---------------------------------------------------------------------------
-- How a research position was reached: what was asked, searched, opened,
-- saved, set aside, checked and concluded, by whom and when. Append-only.
CREATE TABLE IF NOT EXISTS matter_research_events (
    id                    BIGSERIAL PRIMARY KEY,
    organization_id       BIGINT NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,
    matter_id             BIGINT NOT NULL REFERENCES workspace_matters(id) ON DELETE CASCADE,
    question_id           BIGINT REFERENCES matter_research_questions(id) ON DELETE SET NULL,
    run_id                BIGINT REFERENCES matter_research_runs(id) ON DELETE SET NULL,
    item_id               BIGINT REFERENCES matter_research_items(id) ON DELETE SET NULL,
    event                 TEXT NOT NULL
                          CHECK (event IN ('created', 'edited', 'searched', 'result_opened', 'result_saved',
                                           'result_rejected', 'source_verified', 'treatment_checked',
                                           'compared', 'conclusion_edited', 'conclusion_confirmed',
                                           'status_changed', 'transferred', 'exported', 'shared', 'archived',
                                           'restored', 'deleted')),
    case_uid              TEXT,
    detail                JSONB NOT NULL DEFAULT '{}'::jsonb,
    actor_user_id         BIGINT REFERENCES app_users(id) ON DELETE SET NULL,
    created_at            TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS matter_research_events_list_idx
    ON matter_research_events (matter_id, id DESC);
CREATE INDEX IF NOT EXISTS matter_research_events_question_idx
    ON matter_research_events (question_id, id DESC) WHERE question_id IS NOT NULL;

-- ---------------------------------------------------------------------------
-- Derived treatment of one judgment by another
-- ---------------------------------------------------------------------------
-- Not matter data. One row says: in this paragraph, the citing judgment
-- speaks of the cited one in these words, which read as this relation. The
-- paragraph is kept so the reading can be checked. `method` and
-- `method_version` say how it was read; `checked_at` says when.
CREATE TABLE IF NOT EXISTS authority_treatments (
    id                    BIGSERIAL PRIMARY KEY,
    cited_case_uid        TEXT NOT NULL,
    citing_case_uid       TEXT NOT NULL,
    relation              TEXT NOT NULL
                          CHECK (relation IN ('followed', 'applied', 'relied_on', 'approved', 'explained',
                                              'distinguished', 'doubted', 'questioned', 'criticised',
                                              'overruled', 'reversed', 'referred')),
    -- `stated`: the paragraph uses the word for it about this judgment.
    -- `indicated`: the word is in the paragraph, near the reference.
    strength              TEXT NOT NULL DEFAULT 'indicated' CHECK (strength IN ('stated', 'indicated')),
    cue                   TEXT,
    passage               TEXT NOT NULL,
    paragraph_number      INTEGER,
    page_number           INTEGER,
    method                TEXT NOT NULL DEFAULT 'rule' CHECK (method IN ('rule', 'model')),
    method_version        TEXT NOT NULL,
    checked_at            TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (cited_case_uid, citing_case_uid, paragraph_number, relation)
);

CREATE INDEX IF NOT EXISTS authority_treatments_cited_idx ON authority_treatments (cited_case_uid, relation);

-- Which citing judgments have been read for a cited one, so "checked 60 of
-- 212" can be said, and a judgment that mentions another with no word of
-- treatment is not read again every time.
CREATE TABLE IF NOT EXISTS authority_treatment_checks (
    cited_case_uid        TEXT NOT NULL,
    citing_case_uid       TEXT NOT NULL,
    found                 INTEGER NOT NULL DEFAULT 0,
    method_version        TEXT NOT NULL,
    checked_at            TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (cited_case_uid, citing_case_uid)
);
