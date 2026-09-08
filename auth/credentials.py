"""Passwords, TOTP enrolment and backup codes.

All of it sits behind `user_credentials`, one row per user, created lazily the
first time a password is set. Kept apart from `user_profiles` so rendering a
profile never selects a secret.
"""
from __future__ import annotations

import base64
import io
import secrets
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import bcrypt
import pyotp

from Backend.db import as_jsonb, execute, fetch_one, to_jsonable

ISSUER = "Madhav.ai"
MIN_PASSWORD_LENGTH = 8
BACKUP_CODE_COUNT = 8
MAX_FAILED_ATTEMPTS = 8
LOCKOUT_MINUTES = 15

# bcrypt silently ignores everything past 72 bytes, which would make two long
# passwords sharing a prefix interchangeable. Reject rather than truncate.
MAX_PASSWORD_BYTES = 72


class CredentialError(Exception):
    """A caller-visible problem: weak password, wrong code, locked account."""


# -- Passwords --------------------------------------------------------------

def validate_password(password: str) -> None:
    """The same rules ChangePasswordDialog enforces in the browser. Restated
    here because client-side validation is a convenience, not a control."""
    if len(password) < MIN_PASSWORD_LENGTH:
        raise CredentialError("New password must be at least 8 characters.")
    if len(password.encode("utf-8")) > MAX_PASSWORD_BYTES:
        raise CredentialError("That password is too long.")
    if not any(c.isdigit() for c in password) or not any(c.isalpha() for c in password):
        raise CredentialError("Use a mix of letters and numbers.")


def hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt()).decode("ascii")


def verify_password(password: str, hashed: Optional[str]) -> bool:
    if not hashed or not password:
        return False
    try:
        return bcrypt.checkpw(password.encode("utf-8"), hashed.encode("ascii"))
    except (ValueError, TypeError):
        return False


# -- The credentials row ----------------------------------------------------

def get_credentials(user_id: int) -> Optional[Dict[str, Any]]:
    return fetch_one("SELECT * FROM user_credentials WHERE user_id = %s", [user_id])


def _ensure_row(user_id: int) -> None:
    execute(
        "INSERT INTO user_credentials(user_id) VALUES (%s) ON CONFLICT (user_id) DO NOTHING",
        [user_id],
    )


def set_password(user_id: int, password: str) -> None:
    validate_password(password)
    _ensure_row(user_id)
    execute(
        """
        UPDATE user_credentials
        SET password_hash = %s, password_updated_at = NOW(), updated_at = NOW(),
            failed_attempts = 0, locked_until = NULL
        WHERE user_id = %s
        """,
        [hash_password(password), user_id],
    )


def has_password(user_id: int) -> bool:
    row = fetch_one("SELECT password_hash FROM user_credentials WHERE user_id = %s", [user_id])
    return bool(row and row.get("password_hash"))


def is_locked(row: Optional[Dict[str, Any]]) -> bool:
    if not row or not row.get("locked_until"):
        return False
    locked_until = row["locked_until"]
    if locked_until.tzinfo is None:
        locked_until = locked_until.replace(tzinfo=timezone.utc)
    return locked_until > datetime.now(timezone.utc)


def record_failure(user_id: int) -> None:
    """Count the miss, and lock the account once the misses stop looking like
    typos. Checked before the hash comparison, so a locked account costs no
    bcrypt work."""
    _ensure_row(user_id)
    execute(
        """
        UPDATE user_credentials
        SET failed_attempts = failed_attempts + 1,
            locked_until = CASE WHEN failed_attempts + 1 >= %s
                                THEN NOW() + %s * INTERVAL '1 minute'
                                ELSE locked_until END,
            updated_at = NOW()
        WHERE user_id = %s
        """,
        [MAX_FAILED_ATTEMPTS, LOCKOUT_MINUTES, user_id],
    )


def record_success(user_id: int) -> None:
    execute(
        "UPDATE user_credentials SET failed_attempts = 0, locked_until = NULL, updated_at = NOW() WHERE user_id = %s",
        [user_id],
    )


# -- TOTP -------------------------------------------------------------------

def begin_enrolment(user_id: int, email: str) -> Dict[str, str]:
    """Mint a secret and render its QR.

    The QR is drawn here and returned as a data URI so no QR library has to ship
    in the frontend bundle. The secret is written to the row but `totp_enabled`
    stays false: an enrolment that is started and abandoned protects nothing and
    must not lock anybody out.
    """
    secret = pyotp.random_base32()
    _ensure_row(user_id)
    execute(
        "UPDATE user_credentials SET totp_secret = %s, updated_at = NOW() WHERE user_id = %s",
        [secret, user_id],
    )
    uri = pyotp.TOTP(secret).provisioning_uri(name=email, issuer_name=ISSUER)
    return {"secret": secret, "otpauth_uri": uri, "qr_data_uri": _qr_data_uri(uri)}


def _qr_data_uri(payload: str) -> str:
    import qrcode

    img = qrcode.make(payload)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode("ascii")


def verify_totp(secret: Optional[str], code: str) -> bool:
    if not secret or not code:
        return False
    # valid_window=1 accepts the neighbouring 30s steps, which is what makes
    # this usable on a phone whose clock has drifted a little.
    return pyotp.TOTP(secret).verify(code.strip().replace(" ", ""), valid_window=1)


def confirm_enrolment(user_id: int, code: str) -> List[str]:
    """Verify the first code, switch 2FA on, and return the backup codes.

    They are returned exactly once, in plaintext, and stored only as hashes --
    which is the entire point of a backup code.
    """
    row = get_credentials(user_id)
    if not row or not row.get("totp_secret"):
        raise CredentialError("Start the setup again, no enrolment is in progress.")
    if not verify_totp(row["totp_secret"], code):
        raise CredentialError("That code did not match. Check your authenticator app and try again.")

    codes = generate_backup_codes()
    execute(
        """
        UPDATE user_credentials
        SET totp_enabled = TRUE, totp_confirmed_at = NOW(), backup_codes = %s, updated_at = NOW()
        WHERE user_id = %s
        """,
        [as_jsonb([{"hash": hash_password(c), "used_at": None} for c in codes]), user_id],
    )
    return codes


def disable_totp(user_id: int) -> None:
    execute(
        """
        UPDATE user_credentials
        SET totp_enabled = FALSE, totp_secret = NULL, totp_confirmed_at = NULL,
            backup_codes = '[]'::jsonb, updated_at = NOW()
        WHERE user_id = %s
        """,
        [user_id],
    )


def generate_backup_codes(count: int = BACKUP_CODE_COUNT) -> List[str]:
    # No I, O, 0 or 1: those are the characters people mis-transcribe.
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"

    def block() -> str:
        return "".join(secrets.choice(alphabet) for _ in range(4))

    return [block() + "-" + block() for _ in range(count)]


def regenerate_backup_codes(user_id: int) -> List[str]:
    codes = generate_backup_codes()
    execute(
        "UPDATE user_credentials SET backup_codes = %s, updated_at = NOW() WHERE user_id = %s",
        [as_jsonb([{"hash": hash_password(c), "used_at": None} for c in codes]), user_id],
    )
    return codes


def consume_backup_code(user_id: int, code: str) -> bool:
    """Spend one code. Single use. A spent code is marked, never removed, so the
    count on the Security screen still reflects what was issued."""
    row = get_credentials(user_id)
    if not row:
        return False
    stored = row.get("backup_codes") or []
    candidate = code.strip().upper()
    for entry in stored:
        if entry.get("used_at") or not verify_password(candidate, entry.get("hash")):
            continue
        entry["used_at"] = datetime.now(timezone.utc).isoformat()
        execute(
            "UPDATE user_credentials SET backup_codes = %s, updated_at = NOW() WHERE user_id = %s",
            [as_jsonb(stored), user_id],
        )
        return True
    return False


def security_summary(user_id: int) -> Dict[str, Any]:
    """What the Security screen needs, with no field a secret could leak through."""
    row = get_credentials(user_id)
    codes = (row or {}).get("backup_codes") or []
    return to_jsonable(
        {
            "has_password": bool(row and row.get("password_hash")),
            "password_updated_at": (row or {}).get("password_updated_at"),
            "two_factor_enabled": bool(row and row.get("totp_enabled")),
            "two_factor_confirmed_at": (row or {}).get("totp_confirmed_at"),
            "backup_codes_remaining": sum(1 for c in codes if not c.get("used_at")),
        }
    )
