"""Proving that the person who registered an address can read mail sent to it.

    start(user_id, email, purpose=...)     -> send a code; the account waits on it
    resend(user_id)                        -> a fresh code, at most once a minute
    confirm(user_id, code, ...)            -> the code came back: verified
    mark_verified(cur, user_id, email)     -> proven some other way (an invitation link)
    status(user_id)                        -> what the session endpoint reports
    unverified_holder(email)               -> the account sitting on an address it never confirmed

Registering used to prove nothing. Anyone could create an account under an
address that was not theirs, and that account then looked like every other:
the invitation system would accept it as "the invited person", and the real
owner of the address could never register.

So a new account is **held at the door**. It has a session, because it needs
one to say who is confirming, and that session can do exactly three things:
confirm the code, ask for another, and sign out (`auth/middleware.py`). The
check is one indexed `EXISTS` added to the query that already resolves the
session on every request.

Two purposes share the machinery:

* `registration` — the address the account was created with. This is the one
  that holds the account at the door.
* `change` — a new address asked for from Settings. The account keeps its old
  address, and keeps working, until the new one is confirmed. Writing the new
  address first would let a typo lock someone out of their own account, and
  let a stolen session quietly move an account to another mailbox.

A code is six digits, lives fifteen minutes, and dies after five wrong
guesses. It is stored as a keyed hash, so a copy of the table is not a list of
codes, and it is never logged. Resending is limited per account.

An address nobody confirmed is not held for ever: registering it again takes
it over, and an account that never confirms is removed after a few days
(`orchestration/maintenance.py`). Both go through account erasure, the same
walk a deleted account gets.

Not weighed when sign-in is off (`AUTH_DISABLED`): there is no session to hold
at the door. `EMAIL_VERIFICATION_REQUIRED=false` is a deployment's explicit way
to switch the door off; codes are still sent, and status is still reported.
"""
from __future__ import annotations

import hashlib
import hmac
import logging
import re
import secrets
from datetime import timedelta
from typing import Any

from Backend.authz import clock
from Backend.config import get_settings
from Backend.db import db_cursor, fetch_all, fetch_one
from Backend.messaging import outbox

log = logging.getLogger("madhav.auth.email")

CODE_TTL = timedelta(minutes=15)
CODE_MAX_ATTEMPTS = 5
RESEND_SECONDS = 60
SENDS_PER_HOUR = 5
#: The outbox kind, which is also how a suite finds the message.
MESSAGE_KIND = "email_verification"
#: Days an account may sit unconfirmed before it is removed. A platform
#: setting (`auth.unverified_account_days`); 0 switches the removal off.
DEFAULT_UNVERIFIED_DAYS = 7

_SHAPE = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")


class VerificationError(Exception):
    def __init__(self, code: str, message: str, *, status: int = 400, retry_after: int | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status
        self.retry_after = retry_after


def normalize(email: str | None) -> str:
    """One address, one spelling. Lower-cased only: nothing is guessed about aliases."""
    cleaned = (email or "").strip().lower()
    if not _SHAPE.fullmatch(cleaned):
        raise VerificationError("invalid_email", "Enter a valid email address.", status=422)
    return cleaned


def enforced() -> bool:
    """Whether an unconfirmed account is held at the door on this deployment."""
    s = get_settings()
    return bool(s.email_verification_required) and not s.auth_disabled


def mask(email: str) -> str:
    name, _, domain = (email or "").partition("@")
    return f"{name[:1]}{'*' * max(3, len(name) - 1)}@{domain}" if domain else "your address"


def _code_hash(user_id: int, email: str, code: str) -> str:
    from Backend.auth.challenge import _server_secret

    return hmac.new(_server_secret(), f"{user_id}:{email}:{code}".encode("utf-8"), hashlib.sha256).hexdigest()


def _new_code() -> str:
    return f"{secrets.randbelow(1_000_000):06d}"


def _send(cur, *, user_id: int, email: str, purpose: str, organization_id: int | None,
          deliver: bool = True) -> None:
    """Write a fresh code to the pending row and queue the message, in the caller's transaction.

    `deliver=False` writes the row and mails nothing: the code exists and
    nobody is told it. That is what asking to move an account to an address
    somebody else holds looks like — from the outside, exactly like asking for
    a free one, so the request cannot be used to find out which addresses have
    accounts. The change can never complete (see `confirm`).
    """
    code = _new_code()
    now = clock.now()
    cur.execute(
        """
        INSERT INTO email_verifications (user_id, email, purpose, code_hash, attempts, sends, window_start,
                                         expires_at, last_sent_at)
        VALUES (%s, %s, %s, %s, 0, 1, %s, %s, %s)
        ON CONFLICT (user_id, purpose) WHERE verified_at IS NULL DO UPDATE
           SET email = EXCLUDED.email, code_hash = EXCLUDED.code_hash, attempts = 0,
               expires_at = EXCLUDED.expires_at, last_sent_at = EXCLUDED.last_sent_at,
               sends = CASE WHEN email_verifications.window_start < %s THEN 1
                            ELSE email_verifications.sends + 1 END,
               window_start = CASE WHEN email_verifications.window_start < %s THEN EXCLUDED.window_start
                                   ELSE email_verifications.window_start END
        """,
        [user_id, email, purpose, _code_hash(user_id, email, code), now, now + CODE_TTL, now,
         now - timedelta(hours=1), now - timedelta(hours=1)])
    if not deliver:
        return
    what = ("confirm your email address" if purpose == "registration"
            else "confirm the new email address for your account")
    outbox.queue(
        cur, organization_id=organization_id, recipient=email, kind=MESSAGE_KIND,
        subject="Your Madhav.ai confirmation code",
        body=(f"Your confirmation code is {code}.\n\nEnter it in Madhav.ai to {what}. It expires in "
              f"{int(CODE_TTL.total_seconds() // 60)} minutes.\n\nIf you did not ask for this, you can ignore "
              "this message: nothing changes without the code."))


def address_taken(email: str, *, except_user: int | None = None) -> bool:
    """Whether an account already signs in with this address."""
    return fetch_one("SELECT 1 AS x FROM app_users WHERE lower(email) = %s AND id IS DISTINCT FROM %s",
                     [(email or "").strip().lower(), except_user]) is not None


def start(user_id: int, email: str, *, purpose: str = "registration", organization_id: int | None = None,
          deliver: bool = True) -> None:
    """Begin confirming `email` for this account, replacing any earlier attempt of the same purpose."""
    with db_cursor(commit=True) as cur:
        _send(cur, user_id=user_id, email=normalize(email), purpose=purpose, organization_id=organization_id,
              deliver=deliver)
        _audit(cur, "EMAIL_VERIFICATION_SENT", user_id, organization_id,
               {"purpose": purpose, **({} if deliver else {"delivered": False})})
    _deliver()


#: At most one "someone used your address" notice to an address in this long.
NOTICE_EVERY = timedelta(hours=1)
_NOTICE_SUBJECT = "Someone tried to use your email address on Madhav.ai"


def notify_holder(email: str, *, attempt: str) -> bool:
    """Tell whoever holds an address that it was typed into a form it has no business in.

    The person who typed it is told nothing different from what they would
    have been told for a free address; this is how the real holder finds out.
    Throttled, so the form cannot be used to fill someone's inbox.
    """
    email = (email or "").strip().lower()
    with db_cursor(commit=True) as cur:
        cur.execute("SELECT 1 FROM outbound_messages WHERE recipient = %s AND subject = %s AND created_at > %s",
                    [email, _NOTICE_SUBJECT, clock.now() - NOTICE_EVERY])
        if cur.fetchone():
            return False
        said = ("create a new account with this address" if attempt == "registration"
                else "move another account to this address")
        outbox.queue(
            cur, organization_id=None, recipient=email, kind="security_notice", subject=_NOTICE_SUBJECT,
            body=(f"Someone tried to {said}. Nothing was changed: you already have a Madhav.ai account under "
                  "it, and it is untouched.\n\nIf that was you, sign in as usual. If you closed the account "
                  "recently, signing in will offer to restore it. If it was not you, there is nothing you need "
                  "to do."))
    _deliver()
    return True


def _deliver() -> None:
    # Sent now when mail is configured, so the code arrives while the person is
    # still looking at the form. A failure leaves it queued, as before.
    outbox.try_deliver()


def _audit(cur, event: str, user_id: int, organization_id: int | None, metadata: dict[str, Any]) -> None:
    from Backend.orchestration import audit as audit_stream

    # Behind a savepoint: a record that cannot be written must not take the
    # confirmation it describes down with it.
    cur.execute("SAVEPOINT email_audit")
    try:
        audit_stream.write(cur, event, organization_id=organization_id, actor_id=user_id,
                           resource_type="app_user", resource_id=user_id, metadata=metadata,
                           action="account.email", decision="ALLOW", target_user_id=user_id)
        cur.execute("RELEASE SAVEPOINT email_audit")
    except Exception as exc:  # noqa: BLE001
        cur.execute("ROLLBACK TO SAVEPOINT email_audit")
        log.debug("email audit %s suppressed: %s", event, type(exc).__name__)


def _pending(cur, user_id: int, *, lock: bool = False) -> dict[str, Any] | None:
    """The address this account is confirming: the registration one first."""
    cur.execute(
        "SELECT id, email, purpose, code_hash, attempts, sends, window_start, expires_at, last_sent_at "
        "FROM email_verifications WHERE user_id = %s AND verified_at IS NULL "
        "ORDER BY (purpose = 'registration') DESC, id DESC LIMIT 1" + (" FOR UPDATE" if lock else ""),
        [user_id])
    row = cur.fetchone()
    return dict(row) if row else None


def resend(user_id: int, *, organization_id: int | None = None) -> dict[str, Any]:
    refusal: VerificationError | None = None
    sent_to = ""
    with db_cursor(commit=True) as cur:
        row = _pending(cur, user_id, lock=True)
        now = clock.now()
        if row is None:
            refusal = VerificationError("nothing_pending", "There is no address waiting to be confirmed.", status=409)
        elif row["last_sent_at"] and (now - row["last_sent_at"]).total_seconds() < RESEND_SECONDS:
            wait = int(RESEND_SECONDS - (now - row["last_sent_at"]).total_seconds()) + 1
            refusal = VerificationError("too_soon", "A code was sent a moment ago. Wait before asking for another.",
                                        status=429, retry_after=wait)
        elif row["sends"] >= SENDS_PER_HOUR and row["window_start"] > now - timedelta(hours=1):
            wait = int((row["window_start"] + timedelta(hours=1) - now).total_seconds()) + 1
            refusal = VerificationError("too_many", "Too many codes have been sent. Try again later.",
                                        status=429, retry_after=wait)
        else:
            sent_to = row["email"]
            # A change to an address somebody else holds is never mailed a
            # code, on a resend as on the first request; if the address has
            # since become free, this one is real.
            _send(cur, user_id=user_id, email=row["email"], purpose=row["purpose"],
                  organization_id=organization_id,
                  deliver=row["purpose"] != "change" or not address_taken(row["email"], except_user=user_id))
            _audit(cur, "EMAIL_VERIFICATION_SENT", user_id, organization_id,
                   {"purpose": row["purpose"], "resend": True})
    if refusal is not None:
        raise refusal
    _deliver()
    return {"sent": True, "to": mask(sent_to), "retry_after_s": RESEND_SECONDS,
            "expires_in_seconds": int(CODE_TTL.total_seconds())}


def confirm(user_id: int, code: str, *, organization_id: int | None = None,
            keep_session_uid: str | None = None) -> dict[str, Any]:
    """The code came back. Confirms the registration address, or applies a requested change."""
    code = re.sub(r"\s+", "", code or "")
    refusal: VerificationError | None = None
    result: dict[str, Any] = {}
    previous_email: str | None = None
    with db_cursor(commit=True) as cur:
        row = _pending(cur, user_id, lock=True)
        now = clock.now()
        if row is None:
            refusal = VerificationError("nothing_pending", "There is no address waiting to be confirmed.", status=409)
        elif (not row["code_hash"] or not row["expires_at"] or row["expires_at"] <= now
              or row["attempts"] >= CODE_MAX_ATTEMPTS):
            refusal = VerificationError("code_expired", "That code has expired. Ask for a new one.")
        elif not (re.fullmatch(r"\d{6}", code)
                  and hmac.compare_digest(row["code_hash"], _code_hash(user_id, row["email"], code))):
            # Counted in this transaction, which commits: the refusal is raised
            # after it, so a wrong guess is never rolled back into a free one.
            cur.execute("UPDATE email_verifications SET attempts = attempts + 1, "
                        "code_hash = CASE WHEN attempts + 1 >= %s THEN NULL ELSE code_hash END WHERE id = %s",
                        [CODE_MAX_ATTEMPTS, row["id"]])
            left = CODE_MAX_ATTEMPTS - int(row["attempts"]) - 1
            refusal = (VerificationError("code_incorrect", "That code is not right.") if left > 0 else
                       VerificationError("code_expired", "Too many wrong codes. Ask for a new one."))
        elif row["purpose"] == "change":
            cur.execute("SELECT email FROM app_users WHERE id = %s FOR UPDATE", [user_id])
            previous_email = (cur.fetchone() or {}).get("email")
            cur.execute("SELECT 1 FROM app_users WHERE lower(email) = %s AND id <> %s", [row["email"], user_id])
            if cur.fetchone():
                # Somebody holds it. Said exactly as a wrong code is said, and
                # counted as one, so this cannot be told apart from guessing.
                cur.execute("UPDATE email_verifications SET attempts = attempts + 1, "
                            "code_hash = CASE WHEN attempts + 1 >= %s THEN NULL ELSE code_hash END WHERE id = %s",
                            [CODE_MAX_ATTEMPTS, row["id"]])
                refusal = VerificationError("code_incorrect", "That code is not right.")
            else:
                # The password provider's uid is the address; kept in step so
                # the old address is free for whoever holds it next.
                cur.execute(
                    "UPDATE app_users SET email = %s, updated_at = NOW(), auth_provider_uid = CASE "
                    "WHEN auth_provider = 'password' THEN %s ELSE auth_provider_uid END WHERE id = %s",
                    [row["email"], row["email"], user_id])
                _close(cur, row["id"], "code")
                # A changed address is a high-risk credential event: every
                # other session ends, as it does for a changed password.
                cur.execute("UPDATE auth_sessions SET revoked_at = NOW() WHERE user_id = %s AND revoked_at IS NULL "
                            "AND session_uid::text IS DISTINCT FROM %s", [user_id, keep_session_uid])
                if previous_email:
                    outbox.queue(
                        cur, organization_id=organization_id, recipient=previous_email, kind="security_notice",
                        subject="The email address on your Madhav.ai account was changed",
                        body=("The email address used to sign in to your Madhav.ai account was changed, and other "
                              "sessions were signed out.\n\nIf this was not you, contact support straight away."))
                _audit(cur, "EMAIL_CHANGED", user_id, organization_id, {"via": "code"})
                result = {"verified": True, "purpose": "change", "email": row["email"]}
        else:
            _close(cur, row["id"], "code")
            _audit(cur, "EMAIL_VERIFIED", user_id, organization_id, {"via": "code"})
            result = {"verified": True, "purpose": "registration", "email": row["email"]}
    if refusal is not None:
        raise refusal
    if previous_email:
        _deliver()
    return result


def _close(cur, row_id: int, via: str) -> None:
    cur.execute("UPDATE email_verifications SET verified_at = NOW(), verified_via = %s, code_hash = NULL "
                "WHERE id = %s", [via, row_id])


def mark_verified(cur, user_id: int, email: str, *, via: str, organization_id: int | None = None) -> bool:
    """Record that this account's address was proven another way.

    An invitation is mailed to an address and can only be accepted by the
    account registered under it, so accepting one is the same proof a code is.
    Returns whether anything changed.
    """
    email = (email or "").strip().lower()
    cur.execute("SELECT 1 FROM email_verifications WHERE user_id = %s AND email = %s AND verified_at IS NOT NULL",
                [user_id, email])
    if cur.fetchone():
        return False
    cur.execute("UPDATE email_verifications SET verified_at = NOW(), verified_via = %s, code_hash = NULL "
                "WHERE user_id = %s AND purpose = 'registration' AND verified_at IS NULL AND email = %s "
                "RETURNING id", [via, user_id, email])
    if not cur.fetchone():
        cur.execute("INSERT INTO email_verifications (user_id, email, purpose, verified_at, verified_via) "
                    "VALUES (%s, %s, 'registration', NOW(), %s)", [user_id, email, via])
    _audit(cur, "EMAIL_VERIFIED", user_id, organization_id, {"via": via})
    return True


#: The one thing said when a code offered without a session is not accepted —
#: whether it was wrong, expired, used, or offered for an address that has no
#: account waiting on one. Anything more specific would say which.
REFUSED = "That code is not right, or it has expired."


def _awaiting(email: str) -> int | None:
    """The account registered under this address that is still waiting on its code."""
    row = fetch_one(
        "SELECT u.id FROM app_users u JOIN email_verifications v ON v.user_id = u.id "
        "WHERE lower(u.email) = %s AND u.status = 'active' AND v.purpose = 'registration' "
        "AND v.verified_at IS NULL", [(email or "").strip().lower()])
    return int(row["id"]) if row else None


def confirm_registration(email: str, code: str) -> int:
    """Confirm a new account by address and code, with no session. Returns the account.

    Registration hands out no session — if it did, a registration that answered
    without one would be telling the caller the address was taken. So the code
    is returned together with the address it was mailed to. Guesses are
    counted on the pending row as usual, and every refusal reads the same.
    """
    user_id = _awaiting(email)
    if user_id is None:
        raise VerificationError("code_incorrect", REFUSED)
    try:
        confirm(user_id, code)
    except VerificationError:
        raise VerificationError("code_incorrect", REFUSED) from None
    return user_id


def resend_registration(email: str) -> None:
    """Send a fresh code to an address waiting on one. Says nothing either way.

    The caller is answered identically whether a code went, the address has no
    account, the account is long confirmed, or the limit was reached.
    """
    user_id = _awaiting(email)
    if user_id is None:
        return
    try:
        resend(user_id)
    except VerificationError:
        return


def cancel_change(user_id: int) -> bool:
    with db_cursor(commit=True) as cur:
        cur.execute("DELETE FROM email_verifications WHERE user_id = %s AND purpose = 'change' "
                    "AND verified_at IS NULL RETURNING id", [user_id])
        return cur.fetchone() is not None


def status(user_id: int) -> dict[str, Any]:
    """What a client needs to know: is the address confirmed, and is the account waiting on it."""
    row = fetch_one(
        """
        SELECT u.email,
               EXISTS (SELECT 1 FROM email_verifications v WHERE v.user_id = u.id AND v.verified_at IS NOT NULL
                                                              AND v.email = lower(u.email)) AS verified,
               (SELECT v.email FROM email_verifications v WHERE v.user_id = u.id AND v.purpose = 'registration'
                                                            AND v.verified_at IS NULL) AS awaiting,
               (SELECT v.email FROM email_verifications v WHERE v.user_id = u.id AND v.purpose = 'change'
                                                            AND v.verified_at IS NULL) AS pending_email
        FROM app_users u WHERE u.id = %s
        """, [user_id]) or {}
    return {
        "email_verified": bool(row.get("verified")),
        # Held at the door: nothing but confirming works until this is false.
        "email_verification_required": bool(row.get("awaiting")) and enforced(),
        "email_verification_to": mask(row["awaiting"]) if row.get("awaiting") else None,
        "pending_email": row.get("pending_email"),
    }


def _holds_nothing(user_id: int) -> bool:
    """Whether the account's Personal workspace is empty.

    An account held at the door cannot create anything, so one that never
    confirmed should hold nothing. This is checked rather than assumed: where
    the door has been switched off, or was off for a time, an unconfirmed
    account may be somebody's working account, and nothing here may remove it.
    """
    from Backend.retention import service as retention

    org = fetch_one("SELECT id FROM organizations WHERE org_type = 'individual' AND owner_user_id = %s", [user_id])
    if org is None:
        return True
    for table, _uid in retention.TABLES.values():
        if fetch_one(f"SELECT 1 AS x FROM {table} WHERE organization_id = %s LIMIT 1", [org["id"]]):
            return False
    member = fetch_one("SELECT 1 AS x FROM organization_members m JOIN organizations o ON o.id = m.organization_id "
                       "WHERE m.user_id = %s AND o.org_type = 'firm'", [user_id])
    return member is None


def unverified_holder(email: str) -> int | None:
    """An account under this address that was created, sent a code, never confirmed it — and holds nothing.

    Only meaningful where confirmation is enforced: with the door off, an
    unconfirmed account is simply an account.
    """
    if not enforced():
        return None
    row = fetch_one(
        """
        SELECT u.id FROM app_users u
        WHERE lower(u.email) = %s AND u.status <> 'deleted'
          AND EXISTS (SELECT 1 FROM email_verifications v WHERE v.user_id = u.id AND v.purpose = 'registration'
                                                             AND v.verified_at IS NULL)
          AND NOT EXISTS (SELECT 1 FROM email_verifications v WHERE v.user_id = u.id AND v.verified_at IS NOT NULL)
        """, [(email or "").strip().lower()])
    if row is None or not _holds_nothing(int(row["id"])):
        return None
    return int(row["id"])


def stale_unverified(days: int, *, limit: int = 100) -> list[int]:
    """Accounts that have sat unconfirmed for longer than `days`, and hold nothing.

    Empty where confirmation is not enforced, and never an account with work
    in it: this list is what housekeeping erases.
    """
    if days <= 0 or not enforced():
        return []
    rows = fetch_all(
        """
        SELECT u.id FROM app_users u
        WHERE u.status <> 'deleted' AND u.created_at < NOW() - make_interval(days => %s)
          AND EXISTS (SELECT 1 FROM email_verifications v WHERE v.user_id = u.id AND v.purpose = 'registration'
                                                             AND v.verified_at IS NULL)
          AND NOT EXISTS (SELECT 1 FROM email_verifications v WHERE v.user_id = u.id AND v.verified_at IS NOT NULL)
        ORDER BY u.id LIMIT %s
        """, [int(days), limit])
    return [int(r["id"]) for r in rows if _holds_nothing(int(r["id"]))]
