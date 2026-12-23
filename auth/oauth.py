"""Social sign-in: Google and Apple, by redirect, issuing this app's own session.

Written 10 Dec 2026 for `LOGIN_SOCIAL_AUTH_HANDOFF.md`. The frontend shipped two
disabled buttons; this is what makes them real. Nothing here touches the
password path.

## The shape, and why

A **redirect flow**: the browser is sent to the provider, the provider sends it
back to a callback here, and this code exchanges the authorization code
server-to-server. Deliberately **not** a provider SDK or button widget, for a
reason that is this app's standing posture rather than a preference: a widget
needs the provider's script in the page, which means `script-src`,
`frame-src` and `connect-src` entries in `next.config.ts`'s static CSP and a
third-party script running beside a legal workspace. A redirect needs **no CSP
change at all** — it is a navigation out and a server callback back. If anyone
later swaps in the widget, the CSP is part of that change, not an afterthought.

On success the callback calls the **same `_issue_session`** the password path
uses (`auth/router.py`), so the cookie, its flags and its TTL are identical and
there is one session mechanism in the product, not two. No provider token is
stored, and none reaches the browser: the session stays the httpOnly cookie.

## Configured, unconfigured, and unavailable are three different answers

- **configured** — the credentials are set; the button works.
- **not configured** — the credentials are empty. The honest default, and the
  same posture WhatsApp has in `client_comms/policy.py`: say the channel is not
  set up, never substitute something else.
- **unavailable** — it cannot be configured on this deployment however many
  credentials are supplied. **Apple is in this state**, and it is not a
  judgement about Apple: its "client secret" is an **ES256 JWT this code must
  sign itself**, and `cryptography` is not installed here. Reporting that by
  name is the point; a provider that fails at the token exchange after
  redirecting somebody to Apple and back would be worse than a disabled button.

## State and PKCE are not optional

The callback is a GET (or, for Apple, a form POST) from a third party, so
without binding it is a CSRF hole: anyone can make a victim's browser hit the
callback with an attacker's code and link the attacker's identity to the
victim's session. So:

- a random **nonce** goes to the provider as `state`,
- the nonce, the **PKCE verifier**, the provider name and an expiry go into an
  httpOnly cookie, HMAC-signed with a server secret,
- the callback requires both, checks the signature and expiry, and compares the
  returned `state` with the cookie's nonce using `compare_digest`.

The cookie is what makes it the *same browser*; the signature is what stops the
cookie being forged. Mirrors `auth/challenge.py`'s mechanism (same HMAC-over-
base64 shape) with its **own** secret, so rotating one does not invalidate the
other's in-flight tokens.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import time
from typing import Any, Dict, Optional, Tuple
from urllib.parse import urlencode

import httpx

from Backend.config import get_settings
from Backend.db import as_jsonb, execute, fetch_one, table_exists

#: How long a sign-in attempt may sit between leaving for the provider and
#: coming back. Long enough to pick an account and type a password, short
#: enough that a leaked state cookie is worth little.
STATE_TTL_SECONDS = 600

#: The cookie carrying the signed state. Path-scoped to the callback so it is
#: not sent with ordinary API traffic.
STATE_COOKIE = "madhav_oauth_state"
STATE_COOKIE_PATH = "/auth/oauth"

_SECRET_KEY = "auth.oauth_state_secret"
_cached_secret: Optional[bytes] = None

GOOGLE = "google"
APPLE = "apple"
PROVIDERS: Tuple[str, ...] = (GOOGLE, APPLE)

_ENDPOINTS = {
    GOOGLE: {
        "authorize": "https://accounts.google.com/o/oauth2/v2/auth",
        "token": "https://oauth2.googleapis.com/token",
        "issuers": ("https://accounts.google.com", "accounts.google.com"),
        "scope": "openid email profile",
    },
    APPLE: {
        "authorize": "https://appleid.apple.com/auth/authorize",
        "token": "https://appleid.apple.com/auth/token",
        "issuers": ("https://appleid.apple.com",),
        "scope": "name email",
    },
}


class OAuthError(Exception):
    """A refusal with a code the router maps to a status.

    `code` is one of:
      unknown_provider | provider_not_configured | provider_unavailable
      | identities_not_installed | invalid_state | exchange_failed
      | email_unverified | no_email | link_refused
    """

    def __init__(self, code: str, message: str, *, status: int = 400):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


# ── Configuration ────────────────────────────────────────────────────────────

def _apple_dependency_missing() -> bool:
    """Whether Apple's client-secret JWT can be signed at all here.

    Apple requires ES256 over its private key. No `cryptography`, no signature,
    no token exchange — so this is checked before anything is reported as
    configured rather than discovered at the exchange.
    """
    try:
        import cryptography  # noqa: F401
    except Exception:
        return True
    return False


def provider_state(provider: str) -> Dict[str, Any]:
    """`{provider, configured, reason, detail}` — what the sign-in screen asks for.

    The frontend enables a button from this rather than from a hard-coded list,
    so adding credentials lights it up with no code change, and a provider that
    cannot work says so in words the screen can show.

    ⚠️ **`reason` is read by a visitor who is not signed in, so it names no
    package, file or setting.** It used to: Apple's read "it needs the
    'cryptography' package to sign Apple's client secret, which is not
    installed", and the sign-in and register pages printed that sentence to
    anybody who opened them. A stranger cannot act on it, it describes this
    deployment's innards, and it reads as something broken rather than something
    switched off.

    **`detail` carries the operator's half**, which is why this is a split and
    not a deletion — the distinction is worth keeping and only one side of it
    belongs on a public page. Same shape as the document reader's `reason`
    against `missing`, and for the same reason.
    """
    if provider not in PROVIDERS:
        raise OAuthError("unknown_provider", f"Unknown sign-in provider: {provider!r}", status=404)
    s = get_settings()
    if provider == GOOGLE:
        if s.google_oauth_client_id and s.google_oauth_client_secret:
            return {"provider": provider, "configured": True, "reason": None, "detail": None}
        return {"provider": provider, "configured": False,
                "reason": "Google sign-in is not set up on this deployment.",
                "detail": "Set GOOGLE_OAUTH_CLIENT_ID and GOOGLE_OAUTH_CLIENT_SECRET."}

    # Apple. Dependency first: it is the one that cannot be fixed with a value.
    if _apple_dependency_missing():
        return {"provider": provider, "configured": False,
                "reason": "Apple sign-in is not available on this deployment.",
                "detail": "It needs the 'cryptography' package to sign Apple's client "
                          "secret, which is not installed. No credential will fix this."}
    if s.apple_oauth_service_id and s.apple_oauth_team_id and s.apple_oauth_key_id \
            and s.apple_oauth_private_key:
        return {"provider": provider, "configured": True, "reason": None, "detail": None}
    return {"provider": provider, "configured": False,
            "reason": "Apple sign-in is not set up on this deployment.",
            "detail": "Set APPLE_OAUTH_SERVICE_ID, APPLE_OAUTH_TEAM_ID, APPLE_OAUTH_KEY_ID "
                      "and APPLE_OAUTH_PRIVATE_KEY."}


def all_provider_states() -> list[Dict[str, Any]]:
    return [provider_state(p) for p in PROVIDERS]


def _require_configured(provider: str) -> None:
    state = provider_state(provider)
    if state["configured"]:
        return
    # An unmeetable requirement and an unset credential are different answers.
    if provider == APPLE and _apple_dependency_missing():
        raise OAuthError("provider_unavailable", state["reason"] or "", status=503)
    raise OAuthError("provider_not_configured", state["reason"] or "", status=503)


def installed() -> bool:
    """Whether `schema/oauth_identities.sql` has been applied."""
    return table_exists("app_user_identities")


def _require_installed() -> None:
    if not installed():
        raise OAuthError(
            "identities_not_installed",
            "Social sign-in is not set up on this deployment: schema/oauth_identities.sql "
            "has not been applied.",
            status=503,
        )


# ── Signed state + PKCE ──────────────────────────────────────────────────────

def _server_secret() -> bytes:
    """A secret of this module's own, created on first use.

    Same storage as `auth/challenge.py` uses, under a different key on purpose:
    rotating the challenge secret should not void in-flight sign-ins, and vice
    versa.
    """
    global _cached_secret
    if _cached_secret is not None:
        return _cached_secret
    row = fetch_one("SELECT config_value FROM system_config WHERE config_key = %s", [_SECRET_KEY])
    value = (row or {}).get("config_value") or {}
    token = value.get("secret") if isinstance(value, dict) else None
    if not token:
        token = secrets.token_urlsafe(48)
        execute(
            """
            INSERT INTO system_config(config_key, config_value)
            VALUES (%s, %s)
            ON CONFLICT (config_key) DO UPDATE SET config_value = EXCLUDED.config_value
            """,
            [_SECRET_KEY, as_jsonb({"secret": token})],
        )
    _cached_secret = token.encode("utf-8")
    return _cached_secret


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _sign(body: str) -> str:
    return _b64(hmac.new(_server_secret(), body.encode("ascii"), hashlib.sha256).digest())


def redirect_uri(provider: str) -> str:
    """Must match what is registered with the provider, byte for byte."""
    base = get_settings().oauth_redirect_base.rstrip("/")
    return f"{base}/auth/oauth/{provider}/callback"


def begin(provider: str, *, next_path: str = "/") -> Tuple[str, str]:
    """Start a sign-in. Returns `(authorize_url, state_cookie_value)`.

    The caller sets the cookie httpOnly and redirects to the URL. PKCE is sent
    even to providers that would accept the exchange without it: it costs one
    hash and removes the stolen-code attack entirely.
    """
    if provider not in PROVIDERS:
        raise OAuthError("unknown_provider", f"Unknown sign-in provider: {provider!r}", status=404)
    _require_configured(provider)
    _require_installed()

    nonce = secrets.token_urlsafe(24)
    verifier = secrets.token_urlsafe(48)
    challenge = _b64(hashlib.sha256(verifier.encode("ascii")).digest())

    payload = json.dumps(
        {"n": nonce, "v": verifier, "p": provider, "x": next_path,
         "exp": int(time.time()) + STATE_TTL_SECONDS},
        separators=(",", ":"),
    ).encode("utf-8")
    body = _b64(payload)
    cookie = body + "." + _sign(body)

    s = get_settings()
    params = {
        "client_id": s.google_oauth_client_id if provider == GOOGLE else s.apple_oauth_service_id,
        "redirect_uri": redirect_uri(provider),
        "response_type": "code",
        "scope": _ENDPOINTS[provider]["scope"],
        "state": nonce,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    }
    if provider == GOOGLE:
        # `select_account` so a shared machine does not silently reuse whoever
        # was signed in to Google last.
        params["prompt"] = "select_account"
    else:
        # Apple returns the id token by form POST when any scope is requested.
        params["response_mode"] = "form_post"
    url = _ENDPOINTS[provider]["authorize"] + "?" + urlencode(params)
    return url, cookie


def consume_state(cookie_value: Optional[str], returned_state: Optional[str],
                  provider: str) -> Dict[str, Any]:
    """Verify the callback belongs to this browser's own sign-in attempt.

    Every failure is the same refusal with the same message: which of the checks
    failed is not something a caller should be able to probe.
    """
    bad = OAuthError("invalid_state", "This sign-in link is no longer valid. Please try again.")
    if not cookie_value or "." not in cookie_value or not returned_state:
        raise bad
    body, _, signature = cookie_value.partition(".")
    try:
        if not hmac.compare_digest(_sign(body), signature):
            raise bad
        payload = json.loads(_unb64(body))
    except OAuthError:
        raise
    except Exception:
        raise bad
    if int(payload.get("exp", 0)) < int(time.time()):
        raise bad
    if payload.get("p") != provider:
        raise bad
    if not hmac.compare_digest(str(payload.get("n", "")), str(returned_state)):
        raise bad
    return {"verifier": str(payload["v"]), "next": str(payload.get("x") or "/")}


# ── The code exchange ────────────────────────────────────────────────────────

def _apple_client_secret() -> str:
    """Apple's client secret: an ES256 JWT this code signs, which expires.

    Only reached when `cryptography` is present — `_require_configured` refuses
    `provider_unavailable` before this otherwise. Signed per exchange rather
    than cached, because it is short-lived by design and re-signing is cheap.
    """
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec, utils as asym_utils

    s = get_settings()
    now = int(time.time())
    header = {"alg": "ES256", "kid": s.apple_oauth_key_id, "typ": "JWT"}
    claims = {
        "iss": s.apple_oauth_team_id,
        "iat": now,
        "exp": now + 300,
        "aud": "https://appleid.apple.com",
        "sub": s.apple_oauth_service_id,
    }
    signing_input = (
        _b64(json.dumps(header, separators=(",", ":")).encode())
        + "." + _b64(json.dumps(claims, separators=(",", ":")).encode())
    )
    key = serialization.load_pem_private_key(
        s.apple_oauth_private_key.encode("utf-8"), password=None)
    der = key.sign(signing_input.encode("ascii"), ec.ECDSA(hashes.SHA256()))
    # JOSE wants the raw r||s pair, not the DER sequence OpenSSL returns.
    r, sv = asym_utils.decode_dss_signature(der)
    raw = r.to_bytes(32, "big") + sv.to_bytes(32, "big")
    return signing_input + "." + _b64(raw)


def _claims_of(id_token: str, provider: str) -> Dict[str, Any]:
    """Read and validate the ID token's claims.

    ⚠️ **The signature is deliberately not verified here, and that is sound
    only because of how the token arrived.** OpenID Connect Core 3.1.3.7 says
    that when the ID token is received by direct communication between the
    client and the token endpoint, TLS server authentication MAY be used to
    validate the issuer in place of checking the signature. That is exactly the
    case: this process POSTed to the provider's own token endpoint over HTTPS
    with certificate verification on, and read the response body. There is no
    third party in the path who could have substituted a token.

    It would **not** be sound for a token arriving any other way — from the
    browser, from a redirect fragment, from a client-side SDK. If anyone adds
    such a path, it must verify the signature against the provider's JWKS, and
    that needs `cryptography`, which is not installed here. Hence no such path.

    `iss`, `aud` and `exp` are still checked, because TLS proves who sent the
    token, not what is in it.
    """
    parts = id_token.split(".")
    if len(parts) != 3:
        raise OAuthError("exchange_failed", "The provider's response was not understood.")
    try:
        claims = json.loads(_unb64(parts[1]))
    except Exception:
        raise OAuthError("exchange_failed", "The provider's response was not understood.")

    s = get_settings()
    expected_aud = s.google_oauth_client_id if provider == GOOGLE else s.apple_oauth_service_id
    if claims.get("iss") not in _ENDPOINTS[provider]["issuers"]:
        raise OAuthError("exchange_failed", "The provider's response was not understood.")
    aud = claims.get("aud")
    aud_list = aud if isinstance(aud, list) else [aud]
    if expected_aud not in aud_list:
        raise OAuthError("exchange_failed", "The provider's response was not understood.")
    if int(claims.get("exp", 0)) < int(time.time()):
        raise OAuthError("exchange_failed", "The provider's response had already expired.")
    if not claims.get("sub"):
        raise OAuthError("exchange_failed", "The provider's response carried no account id.")
    return claims


def exchange(provider: str, code: str, verifier: str) -> Dict[str, Any]:
    """Trade the authorization code for the ID token's claims.

    Server-to-server, with TLS verification on — which is what licenses
    `_claims_of` not to check the signature. The provider's body is never put
    into an error message: it is remote content.
    """
    _require_configured(provider)
    s = get_settings()
    data = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": redirect_uri(provider),
        "code_verifier": verifier,
    }
    if provider == GOOGLE:
        data["client_id"] = s.google_oauth_client_id
        data["client_secret"] = s.google_oauth_client_secret
    else:
        data["client_id"] = s.apple_oauth_service_id
        data["client_secret"] = _apple_client_secret()

    try:
        with httpx.Client(timeout=15.0, verify=True, follow_redirects=False) as client:
            res = client.post(_ENDPOINTS[provider]["token"], data=data,
                              headers={"Accept": "application/json"})
    except Exception:
        raise OAuthError("exchange_failed", "Could not reach the sign-in provider.", status=502)
    if res.status_code != 200:
        raise OAuthError("exchange_failed", "The sign-in provider refused the request.", status=502)
    try:
        body = res.json()
    except Exception:
        raise OAuthError("exchange_failed", "The provider's response was not understood.")
    id_token = body.get("id_token")
    if not id_token:
        raise OAuthError("exchange_failed", "The provider returned no identity token.")
    return _claims_of(str(id_token), provider)


# ── Linking an identity to an account ────────────────────────────────────────

def _identity_row(provider: str, subject: str) -> Optional[Dict[str, Any]]:
    return fetch_one(
        "SELECT id, user_id FROM app_user_identities WHERE provider = %s AND provider_subject = %s",
        [provider, subject],
    )


def _verified_user_for(email: str) -> Optional[Dict[str, Any]]:
    """An active account whose address is **already confirmed**, or None.

    The confirmation requirement is the whole safety of linking by email: an
    address somebody typed at registration and never proved is not evidence
    they control it, so linking to it would let anyone who can authenticate
    that address at Google take the account over. A confirmed address has been
    proved by both parties independently.
    """
    return fetch_one(
        """
        SELECT u.id, u.email, u.status
          FROM app_users u
          JOIN email_verifications v
            ON v.user_id = u.id AND v.email = u.email AND v.verified_at IS NOT NULL
         WHERE lower(u.email) = lower(%s) AND u.status = 'active'
         LIMIT 1
        """,
        [email],
    )


def resolve(provider: str, claims: Dict[str, Any]) -> Dict[str, Any]:
    """Decide which account this identity signs in as.

    The rule, chosen deliberately (see the hand-off note's open question):

      1. **Subject already linked** → that account. The subject is the identity,
         so this needs nothing else.
      2. **Not linked, provider says the email is verified, and an active
         account with that address is already confirmed** → link and sign in.
      3. **Not linked, and no such account** → a new account is created by the
         caller (`register_via_provider`).
      4. **Not linked, and an account with that address exists but is NOT
         confirmed** → refused, `link_refused`. Not an error in the person's
         doing: it is the one case where linking would be a takeover, so it asks
         them to confirm the address by the ordinary route first.

    An unverified address from the provider is never linked and never used to
    create an account: without it there is no evidence at all.
    """
    _require_installed()
    subject = str(claims["sub"])
    email = (claims.get("email") or "").strip().lower()
    provider_verified = claims.get("email_verified")
    # Apple sends the string "true"; Google sends a boolean.
    verified = provider_verified is True or str(provider_verified).lower() == "true"

    linked = _identity_row(provider, subject)
    if linked:
        execute("UPDATE app_user_identities SET last_used_at = NOW() WHERE id = %s",
                [int(linked["id"])])
        return {"user_id": int(linked["user_id"]), "action": "signed_in"}

    if not email:
        raise OAuthError("no_email",
                         "The sign-in provider did not share an email address, so there is "
                         "nothing to match this to an account.")
    if not verified:
        raise OAuthError("email_unverified",
                         "The sign-in provider has not confirmed that address, so it cannot "
                         "be used to reach an account here.")

    existing = _verified_user_for(email)
    if existing:
        link(int(existing["id"]), provider, subject, email, verified)
        return {"user_id": int(existing["id"]), "action": "linked"}

    unconfirmed = fetch_one(
        "SELECT id FROM app_users WHERE lower(email) = lower(%s) AND status = 'active' LIMIT 1",
        [email],
    )
    if unconfirmed:
        raise OAuthError(
            "link_refused",
            "An account with that address exists but its address has not been confirmed yet. "
            "Confirm it by signing in with a password first, then this will link.",
            status=409,
        )
    return {"user_id": None, "action": "register"}


def link(user_id: int, provider: str, subject: str, email: str, verified: bool) -> None:
    """Record the link. The UNIQUE constraint is the real guard, not this code."""
    _require_installed()
    execute(
        """
        INSERT INTO app_user_identities
            (user_id, provider, provider_subject, email_at_link, email_verified_at_link, last_used_at)
        VALUES (%s, %s, %s, %s, %s, NOW())
        ON CONFLICT (provider, provider_subject) DO UPDATE SET last_used_at = NOW()
        """,
        [int(user_id), provider, subject, email, bool(verified)],
    )


def identities_of(user_id: int) -> list[Dict[str, Any]]:
    """What this account can sign in with. Empty when the schema is unapplied."""
    if not installed():
        return []
    from Backend.db import fetch_all
    return fetch_all(
        "SELECT provider, email_at_link, created_at, last_used_at "
        "FROM app_user_identities WHERE user_id = %s ORDER BY provider",
        [int(user_id)],
    )
