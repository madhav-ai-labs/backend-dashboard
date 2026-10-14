-- Study Mode: what a reader said about an answer.
--
-- Additive and re-runnable. Study conversations themselves are ordinary
-- sessions (workspace_sessions, workspace_messages) of type 'study'; this file
-- adds the one thing Study Mode keeps that a session does not: optional
-- feedback on a single answer.
--
-- A row says which answer (the session and the turn in it), what kind of
-- problem or praise (a fixed list), and an optional short note. It never
-- copies the question or the answer: those are in the session, and go when
-- the session goes (ON DELETE CASCADE).

CREATE TABLE IF NOT EXISTS study_feedback (
    id               BIGSERIAL PRIMARY KEY,
    feedback_uid     UUID NOT NULL DEFAULT gen_random_uuid() UNIQUE,
    organization_id  BIGINT NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,
    user_id          BIGINT REFERENCES app_users(id) ON DELETE CASCADE,
    session_id       BIGINT NOT NULL REFERENCES workspace_sessions(id) ON DELETE CASCADE,
    -- The answer in that conversation: 1 for the first, 2 for the first follow-up, …
    turn             INTEGER NOT NULL CHECK (turn >= 1),
    category         TEXT NOT NULL CHECK (category IN (
                         'helpful', 'not_helpful', 'unclear', 'missing_source', 'incorrect_or_outdated',
                         'wrong_format', 'too_basic', 'too_detailed', 'source_does_not_support')),
    -- What the answer was, for sorting feedback by kind. Not its content.
    presentation     TEXT,
    grounding        TEXT,
    note             TEXT CHECK (note IS NULL OR char_length(note) <= 1000),
    created_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    -- One opinion of each kind per person per answer; saying it again replaces the note.
    UNIQUE (session_id, turn, user_id, category)
);

CREATE INDEX IF NOT EXISTS study_feedback_org_idx ON study_feedback (organization_id, created_at DESC);
CREATE INDEX IF NOT EXISTS study_feedback_session_idx ON study_feedback (session_id);
