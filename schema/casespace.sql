-- CaseSpace: what is recorded about one matter (Backend/casespace/).
--
-- A matter used to be five columns and a jsonb blob. Everything known about a
-- case beyond its title lived in untyped arrays that nothing could trace back
-- to a source. These tables are the context layer: each thing known about a
-- matter is a row that says what it is, where it came from, how it is known
-- (read from a document, typed by a lawyer, confirmed by one) and who changed
-- it when.
--
-- Three rules shape them:
--
--   * Nothing is overwritten. Changing a value writes a new row and marks the
--     old one outdated, so the history of a fact is its rows.
--   * A source that disagrees is kept, not merged. Two current values for one
--     field are a conflict, shown as one, until a lawyer settles it.
--   * What a model produced that would change something already recorded waits
--     in `matter_proposals` for a person. Nothing there alters context until
--     it is accepted.
--
-- Additive only: nothing in schema-v4 is altered. Every row belongs to one
-- matter of one organization. A matter that is purged keeps its row as a
-- tombstone, so the deletion walk (`retention/deletion.py`) empties these
-- tables for it explicitly; the cascade is for the row itself going.
--
-- Idempotent: safe to run repeatedly.

CREATE TABLE IF NOT EXISTS matter_facts (
    id                    BIGSERIAL PRIMARY KEY,
    fact_uid              UUID NOT NULL DEFAULT gen_random_uuid() UNIQUE,
    organization_id       BIGINT NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,
    matter_id             BIGINT NOT NULL REFERENCES workspace_matters(id) ON DELETE CASCADE,

    -- Which thing this is a value of: a key from `casespace/fields.py`
    -- ('arrest_date', 'fir_number', ...) or 'custom:<slug>' for a field the
    -- lawyer added. `label` is kept on the row so a custom field needs no
    -- registry of its own.
    field_key             TEXT NOT NULL,
    label                 TEXT NOT NULL,
    value_type            TEXT NOT NULL DEFAULT 'text'
                          CHECK (value_type IN ('text', 'date', 'datetime', 'time', 'number', 'list')),
    value_text            TEXT NOT NULL,
    -- The comparable form: an ISO date, a number, folded text. Two rows of one
    -- field disagree when these differ, not when their spelling does.
    value_norm            TEXT NOT NULL,

    -- How it is known.
    status                TEXT NOT NULL
                          CHECK (status IN ('extracted', 'suggested', 'user_provided', 'user_confirmed')),
    -- Where it stands now. `current` rows are what the matter says today.
    standing              TEXT NOT NULL DEFAULT 'current'
                          CHECK (standing IN ('current', 'outdated', 'rejected', 'source_removed')),

    -- Where it came from. `origin` is the kind of source; the rest locate it.
    origin                TEXT NOT NULL
                          CHECK (origin IN ('document', 'order', 'hearing', 'note', 'draft', 'research',
                                            'user', 'import')),
    document_id           BIGINT REFERENCES workspace_documents(id) ON DELETE SET NULL,
    page_number           INTEGER,
    chunk_index           INTEGER,
    -- The words of the source this was read from. Removed when its document is.
    quote                 TEXT,
    -- A source that is not a document: a hearing record, a note, a draft.
    source_type           TEXT,
    source_uid            TEXT,
    source_label          TEXT,

    method                TEXT NOT NULL DEFAULT 'user' CHECK (method IN ('user', 'rule', 'model')),
    model_name            TEXT,
    job_id                BIGINT,
    -- The lawyer's own words about it: why it was corrected, or why two values stand.
    explanation           TEXT,
    supersedes_id         BIGINT REFERENCES matter_facts(id) ON DELETE SET NULL,
    created_by_user_id    BIGINT REFERENCES app_users(id) ON DELETE SET NULL,
    confirmed_by_user_id  BIGINT REFERENCES app_users(id) ON DELETE SET NULL,
    confirmed_at          TIMESTAMPTZ,
    standing_changed_by   BIGINT REFERENCES app_users(id) ON DELETE SET NULL,
    standing_changed_at   TIMESTAMPTZ,
    created_at            TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- "What does this matter say today": every read of the context.
CREATE INDEX IF NOT EXISTS matter_facts_current_idx
    ON matter_facts (matter_id, field_key) WHERE standing = 'current';
-- A field's whole history, newest first.
CREATE INDEX IF NOT EXISTS matter_facts_history_idx
    ON matter_facts (matter_id, field_key, id DESC);
-- What was read from one document (its removal, and "open source").
CREATE INDEX IF NOT EXISTS matter_facts_document_idx
    ON matter_facts (document_id) WHERE document_id IS NOT NULL;


-- How a lawyer settled a field whose sources disagreed. A resolution is about
-- one particular set of values (`values_hash`): if another differing value
-- arrives later the set is a new one, and the conflict is open again.
CREATE TABLE IF NOT EXISTS matter_fact_resolutions (
    id                    BIGSERIAL PRIMARY KEY,
    organization_id       BIGINT NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,
    matter_id             BIGINT NOT NULL REFERENCES workspace_matters(id) ON DELETE CASCADE,
    field_key             TEXT NOT NULL,
    values_hash           TEXT NOT NULL,
    -- chose: one value stands and the others are outdated.
    -- kept_all: the values are all true of their sources and stay side by side.
    -- dismissed: there is an explanation, and it is not a conflict.
    resolution            TEXT NOT NULL CHECK (resolution IN ('chose', 'kept_all', 'dismissed')),
    chosen_fact_id        BIGINT REFERENCES matter_facts(id) ON DELETE SET NULL,
    explanation           TEXT,
    resolved_by_user_id   BIGINT REFERENCES app_users(id) ON DELETE SET NULL,
    resolved_at           TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE UNIQUE INDEX IF NOT EXISTS matter_fact_resolutions_set_idx
    ON matter_fact_resolutions (matter_id, field_key, values_hash);


-- The review queue. A proposal is something Madhav worked out that would change
-- what is recorded: a new value for a field that has one, a fact mentioned in
-- passing while drafting, a hearing's outcome read from a note, a next date
-- stated in an order. It names its source and what accepting it would touch.
CREATE TABLE IF NOT EXISTS matter_proposals (
    id                    BIGSERIAL PRIMARY KEY,
    proposal_uid          UUID NOT NULL DEFAULT gen_random_uuid() UNIQUE,
    organization_id       BIGINT NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,
    matter_id             BIGINT NOT NULL REFERENCES workspace_matters(id) ON DELETE CASCADE,

    kind                  TEXT NOT NULL,
    -- One line a lawyer can read without opening it.
    title                 TEXT NOT NULL,
    -- What would be recorded. Its shape is the kind's (`casespace/proposals.py`).
    payload               JSONB NOT NULL DEFAULT '{}'::jsonb,
    -- Which parts of the matter accepting it would touch: 'timeline', 'hearings', ...
    affects               TEXT[] NOT NULL DEFAULT '{}',
    -- Things proposed together from one input (one document, one hearing note).
    batch_uid             UUID,

    origin                TEXT NOT NULL,
    document_id           BIGINT REFERENCES workspace_documents(id) ON DELETE SET NULL,
    page_number           INTEGER,
    quote                 TEXT,
    source_type           TEXT,
    source_uid            TEXT,
    source_label          TEXT,
    method                TEXT NOT NULL DEFAULT 'model' CHECK (method IN ('user', 'rule', 'model')),
    model_name            TEXT,
    job_id                BIGINT,
    created_by_user_id    BIGINT REFERENCES app_users(id) ON DELETE SET NULL,

    status                TEXT NOT NULL DEFAULT 'pending'
                          CHECK (status IN ('pending', 'accepted', 'rejected', 'superseded')),
    decided_by_user_id    BIGINT REFERENCES app_users(id) ON DELETE SET NULL,
    decided_at            TIMESTAMPTZ,
    decision_note         TEXT,
    -- Whether the lawyer changed it before accepting.
    edited                BOOLEAN NOT NULL DEFAULT FALSE,
    -- What accepting it created: {"fact_uid": ...}, {"record_uid": ...}.
    result                JSONB,
    created_at            TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS matter_proposals_queue_idx
    ON matter_proposals (matter_id, status, id DESC);
CREATE INDEX IF NOT EXISTS matter_proposals_document_idx
    ON matter_proposals (document_id) WHERE document_id IS NOT NULL;


-- The people and bodies in a matter: the client, the accused, a witness, the
-- investigating officer, a company, a police station. One row per person, with
-- every role they have and every way their name is written. Two rows that turn
-- out to be one person are merged by a lawyer, never silently, and a merge can
-- be undone (`merged_into_id` is cleared).
CREATE TABLE IF NOT EXISTS matter_entities (
    id                    BIGSERIAL PRIMARY KEY,
    entity_uid            UUID NOT NULL DEFAULT gen_random_uuid() UNIQUE,
    organization_id       BIGINT NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,
    matter_id             BIGINT NOT NULL REFERENCES workspace_matters(id) ON DELETE CASCADE,
    kind                  TEXT NOT NULL DEFAULT 'person'
                          CHECK (kind IN ('person', 'organization', 'public_body', 'place')),
    name                  TEXT NOT NULL,
    normalized_name       TEXT NOT NULL,
    roles                 TEXT[] NOT NULL DEFAULT '{}',
    aliases               TEXT[] NOT NULL DEFAULT '{}',
    contact               JSONB NOT NULL DEFAULT '{}'::jsonb,
    identifiers           JSONB NOT NULL DEFAULT '{}'::jsonb,
    notes                 TEXT,
    status                TEXT NOT NULL DEFAULT 'user_provided'
                          CHECK (status IN ('extracted', 'suggested', 'user_provided', 'user_confirmed')),
    standing              TEXT NOT NULL DEFAULT 'current'
                          CHECK (standing IN ('current', 'archived', 'merged', 'rejected')),
    merged_into_id        BIGINT REFERENCES matter_entities(id) ON DELETE SET NULL,
    origin                TEXT NOT NULL DEFAULT 'user',
    method                TEXT NOT NULL DEFAULT 'user' CHECK (method IN ('user', 'rule', 'model')),
    document_id           BIGINT REFERENCES workspace_documents(id) ON DELETE SET NULL,
    page_number           INTEGER,
    quote                 TEXT,
    created_by_user_id    BIGINT REFERENCES app_users(id) ON DELETE SET NULL,
    confirmed_by_user_id  BIGINT REFERENCES app_users(id) ON DELETE SET NULL,
    created_at            TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at            TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS matter_entities_list_idx
    ON matter_entities (matter_id, standing, normalized_name);


-- Everything in a matter that is a thing with a title and a life of its own:
-- a hearing, an order, an event in the chronology, an issue, a potential
-- contradiction, a gap, an authority, an argument, an item of evidence.
--
-- One table, because they share what matters here — a source, a way of being
-- known, a history, links to one another — and a strict model per kind
-- (`casespace/records.py`) for what they do not share (`data`). `state` is the
-- kind's own vocabulary: a hearing is scheduled or held, a contradiction is
-- potential until a lawyer says otherwise.
CREATE TABLE IF NOT EXISTS matter_records (
    id                    BIGSERIAL PRIMARY KEY,
    record_uid            UUID NOT NULL DEFAULT gen_random_uuid() UNIQUE,
    organization_id       BIGINT NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,
    matter_id             BIGINT NOT NULL REFERENCES workspace_matters(id) ON DELETE CASCADE,
    kind                  TEXT NOT NULL
                          CHECK (kind IN ('hearing', 'order', 'timeline_event', 'issue', 'contradiction', 'gap',
                                          'authority', 'argument', 'evidence')),
    title                 TEXT NOT NULL,
    body                  TEXT,
    state                 TEXT NOT NULL,
    -- When it happened or is to happen, as written and as understood.
    date_text             TEXT,
    occurred_on           DATE,
    data                  JSONB NOT NULL DEFAULT '{}'::jsonb,
    -- What makes two readings the same thing, so a second reading of a
    -- document does not record it twice (`casespace/records.py` builds it).
    dedupe_key            TEXT,

    status                TEXT NOT NULL DEFAULT 'user_provided'
                          CHECK (status IN ('extracted', 'suggested', 'user_provided', 'user_confirmed')),
    standing              TEXT NOT NULL DEFAULT 'current'
                          CHECK (standing IN ('current', 'archived', 'rejected', 'source_removed')),
    origin                TEXT NOT NULL DEFAULT 'user',
    method                TEXT NOT NULL DEFAULT 'user' CHECK (method IN ('user', 'rule', 'model')),
    model_name            TEXT,
    job_id                BIGINT,
    document_id           BIGINT REFERENCES workspace_documents(id) ON DELETE SET NULL,
    page_number           INTEGER,
    quote                 TEXT,
    source_type           TEXT,
    source_uid            TEXT,
    source_label          TEXT,
    -- The calendar entry a hearing is mirrored into. Not a foreign key:
    -- removing the entry must not remove the hearing's record.
    event_uid             UUID,

    version               INTEGER NOT NULL DEFAULT 1,
    created_by_user_id    BIGINT REFERENCES app_users(id) ON DELETE SET NULL,
    updated_by_user_id    BIGINT REFERENCES app_users(id) ON DELETE SET NULL,
    confirmed_by_user_id  BIGINT REFERENCES app_users(id) ON DELETE SET NULL,
    confirmed_at          TIMESTAMPTZ,
    created_at            TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at            TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS matter_records_list_idx
    ON matter_records (matter_id, kind, standing, occurred_on);
CREATE UNIQUE INDEX IF NOT EXISTS matter_records_dedupe_idx
    ON matter_records (matter_id, kind, dedupe_key) WHERE dedupe_key IS NOT NULL;
CREATE INDEX IF NOT EXISTS matter_records_document_idx
    ON matter_records (document_id) WHERE document_id IS NOT NULL;


-- What a record said before each change, so a hearing note or an argument can
-- be compared with what it was and put back.
CREATE TABLE IF NOT EXISTS matter_record_versions (
    id                    BIGSERIAL PRIMARY KEY,
    record_id             BIGINT NOT NULL REFERENCES matter_records(id) ON DELETE CASCADE,
    version               INTEGER NOT NULL,
    title                 TEXT NOT NULL,
    body                  TEXT,
    state                 TEXT NOT NULL,
    date_text             TEXT,
    occurred_on           DATE,
    data                  JSONB NOT NULL DEFAULT '{}'::jsonb,
    changed_by_user_id    BIGINT REFERENCES app_users(id) ON DELETE SET NULL,
    changed_at            TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    change_note           TEXT,
    UNIQUE (record_id, version)
);


-- The connections that make a matter more than a set of lists: this witness
-- gave that statement, this issue rests on that authority, this order came out
-- of that hearing. A link joins any two things in one matter — a record, a
-- person, a document, a draft, a calendar entry, a task, a note, a field of the
-- context, a judgment in the corpus — and says who or what made it.
CREATE TABLE IF NOT EXISTS matter_links (
    id                    BIGSERIAL PRIMARY KEY,
    link_uid              UUID NOT NULL DEFAULT gen_random_uuid() UNIQUE,
    organization_id       BIGINT NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,
    matter_id             BIGINT NOT NULL REFERENCES workspace_matters(id) ON DELETE CASCADE,
    from_type             TEXT NOT NULL,
    from_uid              TEXT NOT NULL,
    to_type               TEXT NOT NULL,
    to_uid                TEXT NOT NULL,
    relation              TEXT NOT NULL DEFAULT 'related',
    note                  TEXT,
    status                TEXT NOT NULL DEFAULT 'user_provided'
                          CHECK (status IN ('suggested', 'user_provided', 'user_confirmed')),
    method                TEXT NOT NULL DEFAULT 'user' CHECK (method IN ('user', 'rule', 'model')),
    created_by_user_id    BIGINT REFERENCES app_users(id) ON DELETE SET NULL,
    created_at            TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (matter_id, from_type, from_uid, to_type, to_uid, relation)
);

CREATE INDEX IF NOT EXISTS matter_links_from_idx ON matter_links (matter_id, from_type, from_uid);
CREATE INDEX IF NOT EXISTS matter_links_to_idx ON matter_links (matter_id, to_type, to_uid);
