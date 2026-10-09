"""Session tokens: mint, resolve, list, revoke.

Opaque random tokens rather than JWTs, deliberately. The Settings > Security
screen lists a user's active sessions and revokes them one at a time, and a
stateless token cannot be revoked without a denylist -- which is this table
with extra steps. Revocation here is a single UPDATE, and "sign out everywhere"
is one statement.

The token itself is never stored. Only its SHA-256 goes in the database, so a
dump of `auth_sessions` hands nobody a live session. SHA-256 rather than bcrypt
is right for this one: the token is 256 bits of `secrets` output, so there is
no dictionary to attack, and this runs on every single request.
"""
from __future__ import annotations

import hashlib
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from Backend.db import execute, fetch_all, fetch_one, to_jsonable

SESSION_COOKIE = "madhav_session"
DEFAULT_TTL_DAYS = 30


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def mint_token() -> str:
    return secrets.token_urlsafe(32)


def create_session(
    user_id: int,
    organization_id: int,
    *,
    user_agent: Optional[str] = None,
    ip_address: Optional[str] = None,
    ttl_days: int = DEFAULT_TTL_DAYS,
) -> tuple[str, Dict[str, Any]]:
    """Returns (raw token, session row). The raw token is shown exactly once --
    it goes straight into the cookie and is never recoverable afterwards."""
    token = mint_token()
    expires_at = datetime.now(timezone.utc) + timedelta(days=ttl_days)
    rows = execute(
        """
        INSERT INTO auth_sessions(user_id, organization_id, token_hash, user_agent, ip_address, expires_at)
        VALUES (%s, %s, %s, %s, %s, %s)
        RETURNING id, session_uid::text, user_id, organization_id, user_agent, ip_address,
                  created_at, last_seen_at, expires_at, revoked_at
        """,
        [user_id, organization_id, _hash_token(token), user_agent, ip_address, expires_at],
        returning=True,
    )
    return token, to_jsonable(rows[0])


def resolve_session(token: str) -> Optional[Dict[str, Any]]:
    """Turn a cookie value into the identity context, or None.

    Returns the same keys `get_dev_context()` does, plus `session_uid`, so the
    result can be handed straight to `context.set_context`.
    """
    if not token:
        return None
    row = fetch_one(
        """
        SELECT s.id AS session_id,
               s.session_uid::text AS session_uid,
               s.user_id,
               s.organization_id,
               u.user_uid::text AS user_uid,
               u.email AS user_email,
               u.status AS user_status,
               o.org_uid::text AS organization_uid,
               -- Still waiting on the code mailed to the address it registered
               -- with (auth/email_verification.py). One indexed probe, here,
               -- so the door needs no query of its own.
               EXISTS (SELECT 1 FROM email_verifications v
                       WHERE v.user_id = u.id AND v.purpose = 'registration'
                         AND v.verified_at IS NULL) AS email_unverified
        FROM auth_sessions s
        JOIN app_users u ON u.id = s.user_id
        JOIN organizations o ON o.id = s.organization_id
        WHERE s.token_hash = %s
          AND s.revoked_at IS NULL
          AND s.expires_at > NOW()
        """,
        [_hash_token(token)],
    )
    if not row or row.get("user_status") == "deleted":
        return None

    # Best-effort: a failed touch must not cost the user their request.
    try:
        execute("UPDATE auth_sessions SET last_seen_at = NOW() WHERE id = %s", [row["session_id"]])
    except Exception:
        pass

    return {
        "organization_id": int(row["organization_id"]),
        "organization_uid": str(row["organization_uid"] or ""),
        "user_id": int(row["user_id"]),
        "user_uid": str(row["user_uid"] or ""),
        "user_email": str(row["user_email"] or ""),
        "session_uid": str(row["session_uid"]),
        "email_unverified": bool(row.get("email_unverified")),
    }


def list_sessions(user_id: int) -> List[Dict[str, Any]]:
    """Live sessions for the Security screen, newest first."""
    return to_jsonable(
        fetch_all(
            """
            SELECT session_uid::text, user_agent, ip_address, created_at, last_seen_at, expires_at
            FROM auth_sessions
            WHERE user_id = %s AND revoked_at IS NULL AND expires_at > NOW()
            ORDER BY last_seen_at DESC, id DESC
            """,
            [user_id],
        )
    )


def revoke_session(session_uid: str, user_id: int) -> bool:
    """Scoped to the owner on purpose -- a uid alone must not revoke someone
    else's session."""
    rows = execute(
        """
        UPDATE auth_sessions SET revoked_at = NOW()
        WHERE session_uid = %s AND user_id = %s AND revoked_at IS NULL
        RETURNING id
        """,
        [session_uid, user_id],
        returning=True,
    )
    return bool(rows)


def revoke_all(user_id: int, *, except_session_uid: Optional[str] = None) -> int:
    sql = "UPDATE auth_sessions SET revoked_at = NOW() WHERE user_id = %s AND revoked_at IS NULL"
    params: list[Any] = [user_id]
    if except_session_uid:
        sql += " AND session_uid <> %s"
        params.append(except_session_uid)
    rows = execute(sql + " RETURNING id", params, returning=True)
    return len(rows or [])
