"""Proof that the person at the keyboard is still the account holder.

    stepup.require(actor, "platform.users.suspend", password=..., totp=...)

A session is evidence that someone signed in once. For suspending an account,
approving a refund or exporting the audit log, that is not enough: a session
left open on a desk, or lifted from a laptop, would be as good as the person.
So the sensitive actions ask again, at the moment of the action.

## What this is, and what it is not

It is `support/service.py::step_up` — which has carried support access in
production — lifted out of `support/` so every sensitive action can use it,
with three things added that the support version did not need:

* **The proof names the capability it was collected for.** Confirming a
  password to export the audit log does not then authorize suspending an
  account. The lookup matches on the capability, so one proof buys one kind of
  action.
* **The proof is single use.** It is spent by the action that uses it, with a
  compare-and-set, so a replay or a second concurrent use finds nothing.
* **The proof expires, and cannot be configured into a session.** The TTL is a
  platform setting; the table has a CHECK capping it at fifteen minutes
  whatever the setting says.

It is *not* a second authorization. `guard.require_capability` still decides
whether the person may do the thing at all; this only decides whether they have
just proved they are themselves. Both are required, in that order — a step-up
on its own authorizes nothing.

## Why expiry is in the WHERE clause

The same reason `support/service.py::live_grant` gives: a sweeper that never
runs must not be able to extend someone's access. `expires_at > NOW()` is part
of every lookup, so a proof cannot outlive its window even if nothing ever
tidies the table.
"""
from __future__ import annotations

from typing import Any

from Backend.authz.principal import Principal
from Backend.db import column_exists, db_cursor, fetch_one, table_exists

#: How long a proof lasts when nothing says otherwise. The table's own CHECK
#: refuses anything over fifteen minutes, so this cannot be widened into a
#: session by configuration.
DEFAULT_TTL_SECONDS = 300
MAX_TTL_SECONDS = 900


class StepUpRequired(Exception):
    """The caller must prove who they are before this action will run.

    Carries `code` so the frontend can tell "ask for a password" apart from
    "that code was wrong" and from "you have no password set", which need three
    different things from the person.
    """

    def __init__(self, code: str, message: str, *, status: int = 403):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


def available() -> bool:
    """Whether this deployment can record a step-up at all.

    `platform_governance.sql` carries the table. Without it the credential
    check below still runs — so a sensitive action is still gated on proving
    who you are — but nothing is recorded and nothing can be reused. That is
    the safe direction to degrade: it costs an extra prompt, never a bypass.

    The columns are checked, not just the table. `consumed_at` and
    `consumed_for` are added by an `ALTER TABLE … ADD COLUMN IF NOT EXISTS`
    further down the same file, and that spelling is itself the evidence that a
    deployment holding the earlier revision is expected. On one of those,
    `table_exists` was true, this returned true, and `consume()` then raised
    `UndefinedColumn` — a 500 at the moment a proof is spent, which is every
    sensitive action, instead of the extra prompt this function is supposed to
    degrade to.
    """
    return table_exists("step_up_events") and column_exists("step_up_events", "consumed_at")


def _ttl_seconds() -> int:
    """The configured window, clamped. Read from `platform_settings` when the
    commercial/authorization schema is present, so it is tunable without a
    deployment."""
    try:
        from Backend.authz import settings as platform_settings

        ttl = platform_settings.get_int("stepup.ttl_seconds", DEFAULT_TTL_SECONDS)
    except Exception:
        ttl = DEFAULT_TTL_SECONDS
    return max(30, min(ttl, MAX_TTL_SECONDS))


def verify_credentials(actor: Principal, *, password: str | None, totp: str | None) -> str:
    """Check the password or the authenticator code. Returns which was used.

    This is `support/service.py::step_up`'s body, unchanged in behaviour: a
    valid authenticator code is preferred when two-factor is on, a password is
    accepted otherwise, and an account with no credential row is told to set a
    password rather than refused obscurely.
    """
    from Backend.auth.credentials import verify_password, verify_totp

    row = fetch_one(
        "SELECT password_hash, totp_secret, totp_enabled FROM user_credentials WHERE user_id = %s",
        [actor.user_id],
    )
    if row is None:
        raise StepUpRequired("step_up_required", "Set a password before taking this action.")
    if row.get("totp_enabled") and totp:
        if not verify_totp(row.get("totp_secret"), totp):
            raise StepUpRequired("step_up_failed", "That code is not right.")
        return "totp"
    if password and verify_password(password, row.get("password_hash")):
        return "password"
    raise StepUpRequired(
        "step_up_required",
        "Confirm your password (or your authenticator code) to take this action.",
    )


def issue(actor: Principal, capability: str, *, password: str | None = None,
          totp: str | None = None) -> dict[str, Any]:
    """Verify credentials and record a single-use proof for `capability`."""
    method = verify_credentials(actor, password=password, totp=totp)
    if not available():
        # Credentials were still checked, so the action is still gated. There
        # is simply nothing to hand back for reuse.
        return {"recorded": False, "method": method, "capability": capability}
    ttl = _ttl_seconds()
    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            INSERT INTO step_up_events (user_id, method, capability, session_uid, expires_at)
            VALUES (%s, %s, %s, %s, NOW() + make_interval(secs => %s))
            RETURNING id, expires_at
            """,
            [actor.user_id, method, capability, actor.session_uid, ttl],
        )
        row = cur.fetchone()
    return {"recorded": True, "id": int(row["id"]), "method": method,
            "capability": capability, "expires_at": row["expires_at"]}


def consume(cur, actor: Principal, capability: str) -> bool:
    """Spend an unspent, unexpired proof for `capability`. True if one was spent.

    Takes the caller's cursor, so the proof is spent in the same transaction as
    the action it authorized — the discipline `orchestration/audit.write` uses.
    A proof can never be spent for work that rolled back, and the work can
    never happen with the proof unspent.

    The compare-and-set is the whole mechanism: `consumed_at IS NULL` in the
    WHERE means two concurrent attempts cannot both find it, and a replay finds
    nothing.
    """
    if not available():
        return False
    cur.execute(
        """
        UPDATE step_up_events
           SET consumed_at = NOW(), consumed_for = %s
         WHERE id = (
                 SELECT id FROM step_up_events
                  WHERE user_id = %s AND capability = %s
                    AND consumed_at IS NULL AND expires_at > NOW()
                  ORDER BY id DESC
                  LIMIT 1
                  FOR UPDATE
               )
        RETURNING id
        """,
        [capability, actor.user_id, capability],
    )
    return cur.fetchone() is not None


def require(actor: Principal, capability: str, *, password: str | None = None,
            totp: str | None = None, cur=None) -> dict[str, Any]:
    """The one call a sensitive handler makes.

    Two ways in, and the caller does not have to care which:

    * credentials were sent with this request, so verify them now; or
    * the person proved themselves moments ago and the proof is unspent, so
      spend it.

    Either way the proof is consumed, so the next action asks again. Raises
    `StepUpRequired` when neither holds — which is the signal the frontend turns
    into a password prompt.

    Pass `cur` to spend the proof inside the action's own transaction. Without
    it the proof is spent in its own, which is right for a handler that only
    reads after the check.
    """
    if password or totp:
        issued = issue(actor, capability, password=password, totp=totp)
        if not issued.get("recorded"):
            return issued
        if cur is not None:
            consume(cur, actor, capability)
        else:
            with db_cursor(commit=True) as own:
                consume(own, actor, capability)
        return issued

    spent = consume(cur, actor, capability) if cur is not None else _consume_own(actor, capability)
    if not spent:
        raise StepUpRequired(
            "step_up_required",
            "Confirm your password (or your authenticator code) to take this action.",
        )
    return {"recorded": True, "method": "reused", "capability": capability}


def _consume_own(actor: Principal, capability: str) -> bool:
    with db_cursor(commit=True) as cur:
        return consume(cur, actor, capability)


def prune(cur, *, keep_days: int = 30) -> int:
    """Drop spent and long-expired proofs. Housekeeping only.

    Nothing depends on this running: every lookup carries its own expiry test.
    Kept for a month because "they were asked, and they answered, at this time"
    is part of the record of a sensitive action.
    """
    if not available():
        return 0
    cur.execute(
        "DELETE FROM step_up_events WHERE created_at < NOW() - make_interval(days => %s)",
        [keep_days],
    )
    return cur.rowcount or 0
