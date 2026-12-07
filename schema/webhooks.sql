-- Outbound signed webhooks: the seam a firm's own automation listens on.
--
-- The founder's decision, recorded in the plan: n8n is **not** the engine.
-- Madhav owns event generation, orchestration, the gate, scheduling, the
-- outbox and delivery tracking. A firm that wants its own automation — file a
-- Drive folder, post to a practice Slack, update a spreadsheet — gets it by
-- *receiving* a signed POST, never by being handed an inbound credential that
-- can act on the workspace. That asymmetry is the whole design:
--
--     Madhav -> (signed POST) -> the firm's n8n        allowed
--     n8n    -> (API key)     -> the firm's workspace  NOT built
--
-- `product/catalog.py` says why the second half stays unbuilt: "A credential
-- that can act on a customer's workspace is an authentication surface of its
-- own — scoping, revocation, rate limiting and a verification path — and half
-- of one would be worse than none." Outbound delivery needs none of that.
--
-- Idempotent: safe to run repeatedly. Apply after authorization.sql (which
-- defines organizations and fn_assert_same_org) and after client_comms.sql
-- (which defines notification_events). Without this file every /webhooks route
-- answers 503 webhooks_not_installed and nothing else in the product changes.
--
--
-- ## There is no secret in this file, and that is deliberate
--
-- A signing secret has to be recoverable in plaintext to sign with, so the
-- usual options are to store it in a column (one database dump leaks every
-- tenant's secret, and a leaked secret lets anyone forge Madhav's identity to
-- that firm's automation) or to encrypt it at rest (which needs a key manager
-- and a `cryptography` dependency this deployment does not have).
--
-- Neither is necessary. The secret is **derived, not stored**:
--
--     secret = HKDF(WEBHOOK_SIGNING_KEY, salt=endpoint_uid, info="v<version>")
--
-- so these tables hold only a uuid and an integer. A dump of this database
-- reveals no secret at all. Rotation is `secret_version + 1` — the old secret
-- becomes underivable the moment the row changes, which is what rotation is
-- supposed to mean. See `webhooks/secrets.py` for the derivation, and for the
-- one operational consequence: rotating WEBHOOK_SIGNING_KEY itself rotates
-- every endpoint in the deployment at once.
--
--
-- ## Why the URL is validated here and again at send
--
-- The URL is attacker-controlled in the sense that matters: an authenticated
-- tenant admin supplies it, and the server then makes a request to it from
-- inside the network. That is server-side request forgery whatever the caller's
-- intent, so `webhooks/guard.py` refuses anything that is not a public https
-- address, and refuses again immediately before each send — a hostname that
-- resolved publicly at save time can resolve to 169.254.169.254 an hour later.

BEGIN;


-- ---------------------------------------------------------------------------
-- Where a firm's automation listens.
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS webhook_endpoints (
    id                   BIGSERIAL PRIMARY KEY,
    endpoint_uid         UUID NOT NULL UNIQUE DEFAULT gen_random_uuid(),
    organization_id      BIGINT NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,

    -- Validated by webhooks/guard.py before it is ever written: https, a
    -- public address, no credentials in the URL, no unusual port.
    url                  TEXT NOT NULL,
    -- What the firm calls it. Shown in the ops list; never sent anywhere.
    description          TEXT NOT NULL DEFAULT '',

    -- The scope. An endpoint receives only the event types named here, so a
    -- firm can send hearing dates to one automation and nothing else to it.
    -- Empty means nothing is delivered, not everything -- a subscription that
    -- defaults to "all" is how a new event type silently starts leaving.
    event_types          TEXT[] NOT NULL DEFAULT '{}',

    status               TEXT NOT NULL DEFAULT 'active'
                         CHECK (status IN ('active', 'paused', 'disabled')),
    -- Set when the server disables an endpoint itself, so the screen can say
    -- why rather than showing a dead endpoint with no explanation.
    disabled_reason      TEXT,

    -- Which derivation the current secret came from. Never a secret.
    secret_version       INT NOT NULL DEFAULT 1 CHECK (secret_version >= 1),
    secret_rotated_at    TIMESTAMPTZ,

    -- Health, for the screen and for the auto-disable rule.
    consecutive_failures INT NOT NULL DEFAULT 0,
    last_success_at      TIMESTAMPTZ,
    last_failure_at      TIMESTAMPTZ,
    last_error_code      TEXT,

    created_by_user_id   BIGINT REFERENCES app_users(id) ON DELETE SET NULL,
    created_at           TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at           TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    -- Optimistic concurrency, the same shape the rest of the product uses.
    version              INT NOT NULL DEFAULT 1
);

CREATE INDEX IF NOT EXISTS webhook_endpoints_org_idx
    ON webhook_endpoints (organization_id, status);


-- ---------------------------------------------------------------------------
-- One row per (endpoint, event): what was sent, or why it was not.
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS webhook_deliveries (
    id                BIGSERIAL PRIMARY KEY,
    delivery_uid      UUID NOT NULL UNIQUE DEFAULT gen_random_uuid(),
    organization_id   BIGINT NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,
    endpoint_id       BIGINT NOT NULL REFERENCES webhook_endpoints(id) ON DELETE CASCADE,

    -- The business event this came from, when there is one. Nullable because a
    -- test ping has no event behind it and is still a delivery with a history.
    event_id          BIGINT REFERENCES notification_events(id) ON DELETE SET NULL,
    event_type        TEXT NOT NULL,

    -- The body as it will be signed, frozen at enqueue. Re-rendering at send
    -- time would let the payload drift from the signature, and would also let
    -- a row's content change after the audit recorded what was about to leave.
    payload           JSONB NOT NULL DEFAULT '{}'::jsonb,

    -- One delivery per endpoint per event, enforced by the database rather
    -- than by remembering to check. A relay that runs twice sends once.
    idempotency_key   TEXT NOT NULL UNIQUE,

    state             TEXT NOT NULL DEFAULT 'pending'
                      CHECK (state IN ('pending', 'sent', 'failed', 'dead', 'refused')),
    -- 'refused' is not a failure: the guard declined to make the request at
    -- all (the URL stopped being public, the endpoint was disabled, the
    -- deployment has no signing key). Keeping it distinct from 'failed' is
    -- what stops a configuration problem from being retried as if it were a
    -- network blip.

    attempts          INT NOT NULL DEFAULT 0,
    available_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    last_error_code   TEXT,
    response_status   INT,
    duration_ms       INT,

    created_at        TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    sent_at           TIMESTAMPTZ
);

-- The relay's claim query: due, not settled, oldest first.
CREATE INDEX IF NOT EXISTS webhook_deliveries_due_idx
    ON webhook_deliveries (available_at, id)
    WHERE state = 'pending';

CREATE INDEX IF NOT EXISTS webhook_deliveries_endpoint_idx
    ON webhook_deliveries (endpoint_id, created_at DESC);

CREATE INDEX IF NOT EXISTS webhook_deliveries_org_idx
    ON webhook_deliveries (organization_id, created_at DESC);


-- ---------------------------------------------------------------------------
-- Every attempt, including the ones that failed. This is the evidence.
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS webhook_attempts (
    id              BIGSERIAL PRIMARY KEY,
    organization_id BIGINT NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,
    delivery_id     BIGINT NOT NULL REFERENCES webhook_deliveries(id) ON DELETE CASCADE,
    attempt_no      INT NOT NULL,

    -- An error *class*, never a message: a remote server's response body can
    -- contain anything, including the payload we just sent it back verbatim.
    outcome         TEXT NOT NULL CHECK (outcome IN ('sent', 'failed', 'refused')),
    error_code      TEXT,
    response_status INT,
    duration_ms     INT,

    -- Which secret signed it. A firm debugging a signature mismatch after a
    -- rotation needs to know which version the attempt used.
    secret_version  INT,
    attempted_at    TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS webhook_attempts_delivery_idx
    ON webhook_attempts (delivery_id, attempt_no);


-- ---------------------------------------------------------------------------
-- Tenant isolation, asserted by the database.
-- ---------------------------------------------------------------------------

DROP TRIGGER IF EXISTS trg_same_org ON webhook_deliveries;
CREATE TRIGGER trg_same_org BEFORE INSERT OR UPDATE ON webhook_deliveries
    FOR EACH ROW EXECUTE FUNCTION fn_assert_same_org('endpoint_id', 'webhook_endpoints',
                                                     'event_id', 'notification_events');

DROP TRIGGER IF EXISTS trg_same_org ON webhook_attempts;
CREATE TRIGGER trg_same_org BEFORE INSERT OR UPDATE ON webhook_attempts
    FOR EACH ROW EXECUTE FUNCTION fn_assert_same_org('delivery_id', 'webhook_deliveries');


COMMIT;
