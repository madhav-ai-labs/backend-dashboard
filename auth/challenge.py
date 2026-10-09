"""The short-lived token between "password accepted" and "second factor accepted".

When an account has 2FA on, a correct password is not yet a session. The server
hands back a challenge instead, and the client returns it alongside the
authenticator code. The challenge has to say who it is for without being
guessable and without becoming a session on its own.

It is an HMAC over `user_id:organization_id:expiry`, keyed by a server secret
kept in the existing `system_config` table. Signed rather than stored so there
is no new table and no cleanup job; kept in the database rather than in memory
so it survives a restart and works if the app is ever run with more than one
worker.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import time
from typing import Any, Dict, Optional

from Backend.db import as_jsonb, execute, fetch_one

CHALLENGE_TTL_SECONDS = 300
_SECRET_KEY = "auth.challenge_secret"
_cached_secret: Optional[bytes] = None


def _server_secret() -> bytes:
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


#: What a challenge is for. A token says which, and is good for nothing else:
#: the one handed out after a correct password (before the second factor) must
#: never be accepted where a fully signed-in step is expected.
SECOND_FACTOR = "2fa"
RESTORE_ACCOUNT = "restore"


def issue(user_id: int, organization_id: int, *, purpose: str = SECOND_FACTOR) -> str:
    payload = json.dumps(
        {"u": int(user_id), "o": int(organization_id), "exp": int(time.time()) + CHALLENGE_TTL_SECONDS,
         "p": purpose},
        separators=(",", ":"),
    ).encode("utf-8")
    body = _b64(payload)
    signature = hmac.new(_server_secret(), body.encode("ascii"), hashlib.sha256).digest()
    return body + "." + _b64(signature)


def verify(token: str, *, purpose: str = SECOND_FACTOR) -> Optional[Dict[str, Any]]:
    """Return {user_id, organization_id} for a valid, unexpired challenge of this purpose."""
    if not token or "." not in token:
        return None
    body, _, signature = token.partition(".")
    expected = hmac.new(_server_secret(), body.encode("ascii"), hashlib.sha256).digest()
    try:
        # compare_digest, not ==, so a wrong signature cannot be found a byte
        # at a time by timing the response.
        if not hmac.compare_digest(expected, _unb64(signature)):
            return None
        payload = json.loads(_unb64(body))
    except Exception:
        return None
    if int(payload.get("exp", 0)) < int(time.time()):
        return None
    # A token issued before purposes existed carries none; it was a
    # second-factor challenge, the only kind there was.
    if payload.get("p", SECOND_FACTOR) != purpose:
        return None
    return {"user_id": int(payload["u"]), "organization_id": int(payload["o"])}
