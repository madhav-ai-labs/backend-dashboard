-- Document formatting: a firm's own house style, and the Word files drafts came from.
--
-- Additive and re-runnable, like every other file here. Two tables, and they
-- answer two different questions:
--
--   format_profiles   how a firm's documents must be presented. Rung 4 of the
--                     resolution ladder in `drafting/docmodel/profile.py`:
--                     system defaults → generic Indian profile → document type
--                     → FIRM TEMPLATE → this document's own overrides. A firm
--                     profile overrides only the leaves it names, so a firm
--                     that cares about margins and nothing else says only that.
--
--   document_sources  the original bytes of an imported `.docx`, kept so that
--                     exporting can patch that package instead of building a
--                     new one. Everything Word can hold that this editor has no
--                     representation for — headers, footers, theme fonts,
--                     custom styles, numbering definitions — survives a
--                     round trip precisely because the package is never rebuilt.
--
-- Both are owned by an organization and go when it does. Neither touches the
-- corpus schema, which belongs to another project and is never migrated here.

CREATE TABLE IF NOT EXISTS format_profiles (
    id                  BIGSERIAL PRIMARY KEY,
    format_profile_uid  UUID NOT NULL DEFAULT gen_random_uuid() UNIQUE,
    organization_id     BIGINT NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,
    created_by          BIGINT REFERENCES app_users(id) ON DELETE SET NULL,

    name                TEXT NOT NULL CHECK (char_length(name) BETWEEN 1 AND 200),
    -- `firm_template` is extracted from an uploaded .docx; `document_type` is a
    -- profile for one kind of pleading; `house` is a firm's default for all of
    -- them. The ladder reads them in that order of specificity.
    kind                TEXT NOT NULL DEFAULT 'firm_template'
                        CHECK (kind IN ('house', 'document_type', 'firm_template')),
    -- Which drafting family this applies to, or '*' for all of them.
    document_family     TEXT NOT NULL DEFAULT '*',

    -- The overrides themselves, in the same shape a profile's `formatting` has.
    -- Partial on purpose: what is absent is inherited, not defaulted.
    spec                JSONB NOT NULL DEFAULT '{}'::jsonb,
    -- Where it came from, mirroring `FormatSource`. A format with no source is
    -- not a format: a firm template is `professional_precedent`, never a
    -- court's prescribed format, and says so.
    source              JSONB NOT NULL DEFAULT '{}'::jsonb,
    -- What the uploaded document held that could not be modelled, so the
    -- firm is told rather than left to discover it.
    unsupported         JSONB NOT NULL DEFAULT '[]'::jsonb,

    schema_version      INTEGER NOT NULL DEFAULT 1,
    is_default          BOOLEAN NOT NULL DEFAULT FALSE,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS format_profiles_org_idx
    ON format_profiles (organization_id, kind);

-- At most one default per organization. A second would make "which format does
-- a new draft use" a question with two answers.
CREATE UNIQUE INDEX IF NOT EXISTS format_profiles_one_default_idx
    ON format_profiles (organization_id)
    WHERE is_default;


CREATE TABLE IF NOT EXISTS document_sources (
    id                   BIGSERIAL PRIMARY KEY,
    document_source_uid  UUID NOT NULL DEFAULT gen_random_uuid() UNIQUE,
    organization_id      BIGINT NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,
    -- The draft this file became, when it became one. A source uploaded as a
    -- firm template has no artifact.
    artifact_id          BIGINT REFERENCES workspace_artifacts(id) ON DELETE CASCADE,

    filename             TEXT NOT NULL,
    byte_size            BIGINT NOT NULL CHECK (byte_size > 0),
    sha256               TEXT NOT NULL,
    -- On disk, not in the column: a .docx with images is megabytes, and
    -- `workspace_artifacts.metadata` is snapshotted into `versions` on every
    -- autosave. Putting a package there would re-snapshot it every 1.5 seconds.
    storage_path         TEXT NOT NULL,

    -- The census: every element kind in the package, and which of them could
    -- not be brought across. Kept so the draft can still say what its original
    -- held long after the import.
    census               JSONB NOT NULL DEFAULT '{}'::jsonb,
    -- Body-level content this editor has no representation for — a text box, a
    -- content control, an embedded chart — stashed as its own XML, keyed by the
    -- anchor left in the draft's HTML. On an `original` export the anchor is
    -- swapped back for the fragment, so the element returns to the document it
    -- came from. Outside the body (headers, styles, numbering, theme) nothing
    -- needs stashing: those parts are never rebuilt.
    preserved            JSONB NOT NULL DEFAULT '[]'::jsonb,
    created_at           TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS document_sources_artifact_idx
    ON document_sources (artifact_id);
CREATE INDEX IF NOT EXISTS document_sources_org_idx
    ON document_sources (organization_id);

-- `preserved` was added to document_sources after this file was first written,
-- and `CREATE TABLE IF NOT EXISTS` above does nothing at all when the table is
-- already there — including adding a column to it. A deployment that applied
-- the earlier file would therefore re-run this one, see no error, and still be
-- missing the column, which `format_profiles.service.available()` reports as
-- "not set up" with no way to fix it by re-running.
--
-- So the column is stated twice: once in the table for a fresh install, and
-- once here for one that already exists. That is what "re-runnable" has to
-- mean for a file that grows.
ALTER TABLE document_sources
    ADD COLUMN IF NOT EXISTS preserved JSONB NOT NULL DEFAULT '[]'::jsonb;
