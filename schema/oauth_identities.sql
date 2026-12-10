-- Social sign-in: the link between an account here and an identity at Google or Apple.
--
-- Written 10 Dec 2026 for LOGIN_SOCIAL_AUTH_HANDOFF.md. The frontend shipped
-- Google / Apple buttons that call nothing; this is the table the real path
-- needs. Idempotent: safe to run repeatedly. Apply after authorization.sql.
--
-- Without this file every /auth/oauth route answers
-- `503 identities_not_installed` naming this filename, and nothing else in the
-- product changes — the password path is untouched and the two buttons on the
-- sign-in screen stay disabled, which is what they already do.
--
--
-- ## Why a table and not two columns on app_users
--
-- `app_users` already carries `auth_provider` and `auth_provider_uid` (today:
-- 'password' and 'local-dev'), and reaching for those would have been the
-- shorter change. Two reasons not to:
--
--   1. **`app_users` is not ours to migrate.** It belongs to the corpus schema
--      ("schema-v4") that lives in a separate project; this code reads and
--      writes those rows and never alters their shape. An ALTER here would be
--      a change to somebody else's table that their next migration would not
--      know about.
--   2. **Those columns hold one identity.** A person who signs in with Google
--      today and Apple tomorrow is the same person, and a single column forces
--      a choice between them — or a second account for the same human, which
--      is the thing the linking rule exists to avoid. One row per provider
--      costs nothing and answers both.
--
-- `auth_provider` on `app_users` keeps its present meaning: how the account was
-- *created*. This table is the authoritative record of what can sign into it.
--
--
-- ## The subject id is the identity, not the email address
--
-- `provider_subject` is the provider's immutable `sub` claim. An email address
-- is not an identity: a Google Workspace address can be reassigned to a new
-- person, and Apple may hand back a private relay address that differs per
-- application. So the UNIQUE constraint is on (provider, provider_subject) and
-- the lookup is by subject. `email_at_link` records the address the account had
-- when the link was made — kept for the audit trail and for telling a person
-- which identity they linked, never used to find the user.
--
-- ⚠️ **One subject links to exactly one account.** The UNIQUE constraint is
-- what makes a stolen or re-pointed provider account unable to attach itself to
-- a second user here, and it is the reason the callback can treat a subject it
-- already knows as "this is that person" without further checks.

CREATE TABLE IF NOT EXISTS app_user_identities (
    id                BIGSERIAL PRIMARY KEY,
    user_id           BIGINT NOT NULL REFERENCES app_users(id) ON DELETE CASCADE,
    provider          TEXT NOT NULL
                      CHECK (provider IN ('google', 'apple')),
    -- The provider's `sub`. Immutable for the life of that provider account.
    provider_subject  TEXT NOT NULL CHECK (length(provider_subject) BETWEEN 1 AND 255),
    -- The address the account carried when this link was made. Audit and
    -- display only; never a lookup key. May be an Apple private relay address.
    email_at_link     TEXT,
    -- Whether the provider asserted the address was verified AT link time.
    -- Recorded because the linking decision turned on it.
    email_verified_at_link BOOLEAN NOT NULL DEFAULT FALSE,
    created_at        TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    last_used_at      TIMESTAMPTZ,

    CONSTRAINT app_user_identities_provider_subject_key
        UNIQUE (provider, provider_subject)
);

-- One identity per provider per account: somebody may link Google and Apple,
-- but not two Google accounts to one user. Two would make "sign out of Google
-- everywhere" ambiguous and give two recovery paths of differing strength.
CREATE UNIQUE INDEX IF NOT EXISTS app_user_identities_user_provider_idx
    ON app_user_identities (user_id, provider);

COMMENT ON TABLE app_user_identities IS
    'Links an app_users row to a Google/Apple identity by the provider''s immutable subject id. '
    'Absence of this table disables social sign-in entirely; the password path does not read it.';
COMMENT ON COLUMN app_user_identities.provider_subject IS
    'The provider''s `sub` claim. The identity. Unique per provider.';
COMMENT ON COLUMN app_user_identities.email_at_link IS
    'Address at link time, for audit and display. Never used to resolve a user.';
