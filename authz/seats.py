"""Seats: how many people an organization has been contracted to have.

    summary(org_id)                 -> purchased / active / pending / available
    reserve(cur, org_id, kind=...)  -> None | SeatLimitReached
    convert(cur, org_id, ...)       -> None | SeatLimitReached
    release(cur, org_id, user_id)   -> None

A seat is consumed by an **active or suspended member whose seat is active**,
and by a **pending invitation** — otherwise a 20-seat contract could be filled
with 20 members and another 20 invitations in flight.

Two decisions worth stating:

* **Suspension keeps the seat.** Suspending someone is reversible and usually
  temporary (leave, an investigation); taking their seat away would mean their
  return depends on a seat being free. Offboarding is what releases a seat.
* **`seat_limit IS NULL` means unlimited**, and enforcement only begins when a
  limit is set. Organizations that predate the commercial layer therefore keep
  working exactly as they did, instead of being locked out of inviting people
  by a number nobody chose for them.

Concurrency: every count runs under `pg_advisory_xact_lock('seats:org:<id>')`
in the caller's transaction, so two administrators inviting into the last seat
cannot both succeed. That is the same locking idiom `orchestration/quotas.py`
uses, and the partial index `organization_members_seat_idx` makes the count
cheap.
"""
from __future__ import annotations

from typing import Any

from Backend.db import db_cursor, fetch_one

#: Member states that hold a seat while their seat itself is active.
HOLDING_STATES = ("active", "suspended")


class SeatLimitReached(Exception):
    """No seat is free. Carries the numbers so the message can be specific."""

    def __init__(self, *, limit: int, used: int, what: str = "add another person"):
        self.limit = limit
        self.used = used
        super().__init__(f"This organization has {limit} seat{'s' if limit != 1 else ''} and "
                         f"{used} in use, so there is no free seat to {what}.")


def lock(cur, org_id: int) -> None:
    """Serialize seat arithmetic for one organization."""
    cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", [f"seats:org:{org_id}"])


def _limit(cur, org_id: int) -> int | None:
    cur.execute("SELECT seat_limit FROM organizations WHERE id = %s", [org_id])
    row = cur.fetchone()
    return None if row is None else row.get("seat_limit")


def _counts(cur, org_id: int, *, exclude_invitation_id: int | None = None) -> tuple[int, int]:
    """(members holding a seat, pending invitations)."""
    cur.execute(
        f"""
        SELECT count(*) AS n FROM organization_members
        WHERE organization_id = %s AND status = ANY(%s) AND COALESCE(seat_status, 'active') = 'active'
        """,
        [org_id, list(HOLDING_STATES)],
    )
    members = int(cur.fetchone()["n"])
    cur.execute(
        """
        SELECT count(*) AS n FROM org_invitations
        WHERE organization_id = %s AND status = 'pending' AND expires_at > NOW()
          AND (%s IS NULL OR id <> %s)
        """,
        [org_id, exclude_invitation_id, exclude_invitation_id],
    )
    pending = int(cur.fetchone()["n"])
    return members, pending


def check(cur, org_id: int, *, what: str = "add another person", exclude_invitation_id: int | None = None,
          extra: int = 1) -> None:
    """Is there room for `extra` more people? Takes the lock; raises if not."""
    lock(cur, org_id)
    limit = _limit(cur, org_id)
    if limit is None:
        return
    members, pending = _counts(cur, org_id, exclude_invitation_id=exclude_invitation_id)
    used = members + pending
    if used + extra > limit:
        _announce_full(org_id, used=used, limit=limit)
        raise SeatLimitReached(limit=limit, used=used, what=what)


def reserve(cur, org_id: int, *, what: str = "invite someone") -> None:
    """Before an invitation is written: a pending invitation holds a seat."""
    check(cur, org_id, what=what)


def convert(cur, org_id: int, *, invitation_id: int) -> None:
    """Before an accepted invitation becomes a membership.

    The invitation's own pending row is excluded from the count, so accepting
    does not look like one more person than it is. Checked again here because
    the limit may have been reduced while the invitation was outstanding.
    """
    check(cur, org_id, what="let this person join", exclude_invitation_id=invitation_id)


def release(cur, org_id: int, user_id: int) -> None:
    """Free the seat a departing member held. Idempotent."""
    cur.execute(
        "UPDATE organization_members SET seat_status = 'inactive' "
        "WHERE organization_id = %s AND user_id = %s AND COALESCE(seat_status, 'active') <> 'inactive'",
        [org_id, user_id],
    )


def summary(org_id: int) -> dict[str, Any]:
    """What the seats panel shows. Read-only, so it takes no lock."""
    with db_cursor() as cur:
        limit = _limit(cur, org_id)
        members, pending = _counts(cur, org_id)
        cur.execute(
            "SELECT count(*) AS n FROM organization_members WHERE organization_id = %s AND status = 'suspended' "
            "AND COALESCE(seat_status, 'active') = 'active'", [org_id])
        suspended = int(cur.fetchone()["n"])
        cur.execute(
            "SELECT count(*) AS n FROM organization_members WHERE organization_id = %s "
            "AND COALESCE(seat_status, 'active') = 'inactive'", [org_id])
        inactive = int(cur.fetchone()["n"])
    used = members + pending
    return {
        "purchased": limit,                     # None = unlimited
        "used": used,
        "active": members - suspended,
        "suspended": suspended,
        "pending": pending,
        "inactive": inactive,
        "available": None if limit is None else max(0, limit - used),
        "unlimited": limit is None,
    }


def available(org_id: int) -> bool:
    s = summary(org_id)
    return s["unlimited"] or (s["available"] or 0) > 0


def set_limit(cur, org_id: int, limit: int | None) -> dict[str, Any]:
    """Change the seat limit.

    A reduction below the number of people already in the organization is
    allowed and **evicts nobody**: it stops new seats being filled. That is the
    standing policy — existing work and existing people are never removed by a
    commercial change — and the caller is told what the overage is so it can
    say so.
    """
    lock(cur, org_id)
    members, pending = _counts(cur, org_id)
    cur.execute("UPDATE organizations SET seat_limit = %s WHERE id = %s RETURNING seat_limit", [limit, org_id])
    cur.fetchone()
    used = members + pending
    return {"purchased": limit, "used": used,
            "over_by": 0 if limit is None else max(0, used - limit)}


def _announce_full(org_id: int, *, used: int, limit: int) -> None:
    """Tell the organization's owners that the ceiling is why somebody could
    not be added — otherwise the refusal only reaches whoever was clicking.

    In its OWN transaction, deliberately: the caller's transaction is about to
    roll back on the refusal, and it would take the notice with it. The event
    being announced is the refusal, which happened regardless.

    Repeats are suppressed for an hour, so a script retrying an invitation
    cannot fill the owners' feed.
    """
    from Backend.notifications.security import notify_security

    try:
        with db_cursor(commit=True) as own:
            own.execute(
                "SELECT 1 AS x FROM notifications WHERE organization_id = %s AND type = 'security' "
                "AND title = %s AND created_at > NOW() - INTERVAL '1 hour' LIMIT 1",
                [org_id, "Every seat is in use"])
            if own.fetchone():
                return
            notify_security(own, "seat_limit_reached", organization_id=org_id, roles=("owner",),
                            link="/settings/seats", detail=f"{used} of {limit}", email=False)
    except Exception:                                      # pragma: no cover - never break the refusal
        return
