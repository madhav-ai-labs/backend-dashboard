-- Accounts: credentials, sessions, profile and preferences.
--
-- Until now identity was a single process-global singleton
-- (`services/dev_context.py`), and everything a user might set about themselves
-- lived in the browser's localStorage: name, photo, theme, notification
-- toggles. That is honest while there is no sign-in, but it means a profile
-- cannot follow the user to a second device, and an avatar large enough to
-- exceed the ~5 MB origin quota failed silently.
--
-- `app_users` and `organizations` are NOT owned by this repository — their DDL
-- lives in the separate `database/` schema-v4 project. Every field added here
-- therefore goes in a side table keyed on `app_users(id)` rather than an
-- ALTER TABLE on a table we do not control. The three columns that already
-- exist upstream (`full_name`, `email`, `phone`) are written in place.
--
-- Idempotent: safe to run repeatedly.

-- ── Credentials ────────────────────────────────────────────────────────────
-- One row per user, created lazily on first password set. Kept apart from
-- `user_profiles` so a query that renders a profile never selects a secret.
CREATE TABLE IF NOT EXISTS user_credentials (
    user_id             BIGINT PRIMARY KEY REFERENCES app_users(id) ON DELETE CASCADE,

    -- bcrypt. NULL means this account has no password yet (the auth-disabled
    -- dev user, or an account created by an external provider).
    password_hash       TEXT,
    password_updated_at TIMESTAMPTZ,

    -- TOTP. The secret is stored only once `totp_enabled` is true; an
    -- enrolment that is started and abandoned leaves nothing behind.
    totp_secret         TEXT,
    totp_enabled        BOOLEAN NOT NULL DEFAULT FALSE,
    totp_confirmed_at   TIMESTAMPTZ,

    -- [{hash, used_at}] — eight single-use codes do not earn their own table,
    -- and marking one used is a single row-locked rewrite of the array.
    backup_codes        JSONB NOT NULL DEFAULT '[]'::jsonb,

    -- Throttling. `locked_until` is checked before the hash is even compared,
    -- so a locked account costs no bcrypt work.
    failed_attempts     INTEGER NOT NULL DEFAULT 0,
    locked_until        TIMESTAMPTZ,

    created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- ── Sessions ───────────────────────────────────────────────────────────────
-- Opaque random tokens, not JWTs. The Security screen lists a user's active
-- sessions and revokes them individually, and a stateless token cannot be
-- revoked without a denylist — which is this table with extra steps. The token
-- itself is never stored: only its SHA-256, so a database leak does not hand
-- anyone a live session.
CREATE TABLE IF NOT EXISTS auth_sessions (
    id                  BIGSERIAL PRIMARY KEY,
    session_uid         UUID NOT NULL DEFAULT gen_random_uuid(),
    user_id             BIGINT NOT NULL REFERENCES app_users(id) ON DELETE CASCADE,
    organization_id     BIGINT NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,

    token_hash          TEXT NOT NULL,

    -- Shown verbatim in the "Active sessions" list, so the user can recognise
    -- the device they are revoking.
    user_agent          TEXT,
    ip_address          TEXT,

    created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    last_seen_at        TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    expires_at          TIMESTAMPTZ NOT NULL,
    revoked_at          TIMESTAMPTZ
);

CREATE UNIQUE INDEX IF NOT EXISTS auth_sessions_token_idx
    ON auth_sessions (token_hash);
CREATE UNIQUE INDEX IF NOT EXISTS auth_sessions_uid_idx
    ON auth_sessions (session_uid);

-- Resolving the cookie runs on every single request, so it must hit an index
-- and never scan. Listing a user's own sessions is the other hot query.
CREATE INDEX IF NOT EXISTS auth_sessions_user_idx
    ON auth_sessions (user_id, created_at DESC);

-- ── Profile ────────────────────────────────────────────────────────────────
-- The identity fields `app_users` has no column for. Typed rather than jsonb:
-- the set is small, fixed and known, and a bar-council number is worth being
-- able to query.
CREATE TABLE IF NOT EXISTS user_profiles (
    user_id             BIGINT PRIMARY KEY REFERENCES app_users(id) ON DELETE CASCADE,

    designation         TEXT,
    bar_id              TEXT,
    firm                TEXT,
    bio                 TEXT,

    -- The monogram tint shown when there is no photo. A value the frontend
    -- picks from its own palette; the backend only stores it.
    monogram_color      TEXT,

    -- Relative to `settings.storage_path`, the same convention
    -- `workspace_documents.storage_path` uses. The photo is a file, not a data
    -- URL: base64 in localStorage approached the origin quota and failed
    -- silently once it did.
    avatar_path         TEXT,
    avatar_mime         TEXT,

    created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- ── Preferences ────────────────────────────────────────────────────────────
-- Deliberately one jsonb document rather than columns. `AppPreferences`
-- (lib/settings-data.ts) is a UI shape that will churn as screens gain
-- settings, nothing here is ever filtered or sorted on, and the whole document
-- is read and written as a unit. Columns would buy nothing and cost a
-- migration per toggle.
CREATE TABLE IF NOT EXISTS user_preferences (
    user_id             BIGINT PRIMARY KEY REFERENCES app_users(id) ON DELETE CASCADE,
    payload             JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
