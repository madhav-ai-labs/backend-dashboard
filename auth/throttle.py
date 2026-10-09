"""Making an address with no account behave like one that has.

    is_locked(email)        -> the same lockout a real account gets
    record_failure(email)   -> count a miss against an address nobody holds
    burn(password)          -> spend what a real password check spends
    prune(days=1)           -> housekeeping

Sign-in answers a wrong password and an unknown address with the same words.
That is not enough on its own, because two other things used to differ:

* **Lockout.** A real account answers `429` after eight wrong passwords. An
  address with no account answered `401` for ever, so nine attempts told a
  caller which addresses were registered. Misses against an unknown address
  are now counted in `login_throttle` under the same rule
  (`credentials.MAX_FAILED_ATTEMPTS`, `credentials.LOCKOUT_MINUTES`).
* **Time.** Checking a password is a bcrypt comparison, a tenth of a second.
  An unknown address returned at once. `burn` does the same work against a
  fixed hash, so the two cannot be told apart by a stopwatch either.

The address is never stored. The key is an HMAC of it under the server's own
secret, so the table is not a list of addresses people tried.
"""
from __future__ import annotations

import hashlib
import hmac
from datetime import datetime, timezone

from Backend.auth import credentials
from Backend.db import execute, fetch_one

_DUMMY_HASH: str | None = None


def _key(email: str) -> str:
    from Backend.auth.challenge import _server_secret

    return hmac.new(_server_secret(), b"login:" + (email or "").strip().lower().encode("utf-8"),
                    hashlib.sha256).hexdigest()


def is_locked(email: str) -> bool:
    row = fetch_one("SELECT locked_until FROM login_throttle WHERE key_hash = %s", [_key(email)])
    until = (row or {}).get("locked_until")
    if until is None:
        return False
    if until.tzinfo is None:
        until = until.replace(tzinfo=timezone.utc)
    return until > datetime.now(timezone.utc)


def record_failure(email: str) -> None:
    """Exactly `credentials.record_failure`, for an address that has no row to count on."""
    execute(
        """
        INSERT INTO login_throttle (key_hash, failed_attempts, updated_at) VALUES (%s, 1, NOW())
        ON CONFLICT (key_hash) DO UPDATE
           SET failed_attempts = login_throttle.failed_attempts + 1,
               locked_until = CASE WHEN login_throttle.failed_attempts + 1 >= %s
                                   THEN NOW() + %s * INTERVAL '1 minute'
                                   ELSE login_throttle.locked_until END,
               updated_at = NOW()
        """,
        [_key(email), credentials.MAX_FAILED_ATTEMPTS, credentials.LOCKOUT_MINUTES],
    )


def burn(password: str) -> None:
    """Do the work of a password check or a password hash, and discard it."""
    global _DUMMY_HASH
    if _DUMMY_HASH is None:
        _DUMMY_HASH = credentials.hash_password("not-a-real-password-0")
    credentials.verify_password(password or "x", _DUMMY_HASH)


def prune(days: int = 1) -> dict[str, int]:
    rows = execute("DELETE FROM login_throttle WHERE updated_at < NOW() - make_interval(days => %s) "
                   "AND (locked_until IS NULL OR locked_until < NOW()) RETURNING key_hash", [int(days)],
                   returning=True)
    return {"login_throttle_rows_removed": len(rows or [])}
