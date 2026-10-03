"""Seats: a 20-seat contract must not silently become unlimited.

    Backend/.venv/Scripts/python.exe Backend/scratchpad/seats_check.py

What is proved here:

* A pending invitation holds a seat, so a limit cannot be exceeded by filling
  it with invitations in flight.
* **Two administrators inviting into the last seat: exactly one succeeds.**
  Driven with two real connections, because a serialized test proves nothing
  about a race.
* Accepting an invitation does not double-count the person it was for.
* Offboarding releases a seat; **suspension keeps one** (it is reversible, and
  coming back should not depend on a seat being free).
* Reducing the limit below the people already present **evicts nobody** and
  reports the overage.
* `seat_limit IS NULL` really means unlimited, so organizations that predate
  the commercial layer keep working.
"""
from __future__ import annotations

import os
import sys
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
os.environ.setdefault("AUTH_DISABLED", "false")
os.environ.setdefault("ORCHESTRATION_WORKERS_ENABLED", "false")
os.environ.setdefault("HEALING_WORKER_ENABLED", "false")

from Backend.authz import admin, seats  # noqa: E402
from Backend.authz.admin import AdminError  # noqa: E402
from Backend.authz.principal import clear_cache  # noqa: E402
from Backend.db import db_cursor, fetch_one  # noqa: E402
from Backend.scratchpad.authz_fixture import Fixture, Suite  # noqa: E402


def main() -> None:
    s = Suite("seats_check")
    fx = Fixture()

    alice = fx.user("Alice")
    bob = fx.user("Bob")
    carol = fx.user("Carol")
    firm = fx.firm("Chambers Seats", owner=alice)
    fx.member(firm, bob, "partner")
    owner = fx.principal(alice, firm)

    # ---------------------------------------------------------------- unlimited
    s.section("no limit means no limit")
    summary = seats.summary(firm.id)
    s.check("a firm with no seat limit reports itself unlimited", summary["unlimited"])
    s.check("…and counts the people it has", summary["used"] == 2, summary)
    s.check("inviting is not blocked", _invite(fx, owner, "unlimited") is not None)
    _clear_invitations(firm.id)

    # ---------------------------------------------------------------- counting
    s.section("a pending invitation holds a seat")
    fx.seat_limit(firm, 4)
    clear_cache()
    first = _invite(fx, owner, "first")
    s.check("an invitation is created", first is not None)
    s.check("it is counted as used", seats.summary(firm.id)["used"] == 3, seats.summary(firm.id))
    s.check("one seat is left", seats.summary(firm.id)["available"] == 1)
    second = _invite(fx, owner, "second")
    s.check("the last seat can be filled", second is not None)
    s.check("no seats remain", seats.summary(firm.id)["available"] == 0)
    refused = Suite.raises(_invite, fx, owner, "third")
    s.check("the next invitation is refused", isinstance(refused, AdminError), type(refused).__name__)
    s.check("…and the message says how many seats there are",
            "4 seats" in str(refused) and "no free seat" in str(refused), str(refused))
    s.check("nothing was written for the refused invitation",
            fetch_one("SELECT count(*) AS n FROM org_invitations WHERE organization_id = %s "
                      "AND status = 'pending'", [firm.id])["n"] == 2)

    # ---------------------------------------------------------------- accepting
    s.section("accepting does not double-count")
    used_before = seats.summary(firm.id)["used"]
    invitee = fx.user("Invitee")
    _set_invitation_email(first["uid"], invitee.email)
    # `invite` hands the admin a link (there is no SMTP in development); the
    # token is its last segment.
    accepted = admin.respond_to_invitation(fx.principal(invitee), first["link"].rsplit("/", 1)[1], accept=True)
    s.check("the invitation is accepted", accepted.get("accepted") is True)
    s.check("the seat count is unchanged — the pending seat became a member",
            seats.summary(firm.id)["used"] == used_before, seats.summary(firm.id))

    # ---------------------------------------------------------------- the race
    s.section("two administrators, one seat")
    _clear_invitations(firm.id)
    fx.seat_limit(firm, seats.summary(firm.id)["used"] + 1)
    clear_cache()
    results: list[object] = []
    barrier = threading.Barrier(2)

    def attempt(n: int) -> None:
        barrier.wait()
        try:
            results.append(_invite(fx, fx.principal(alice, firm), f"race{n}"))
        except Exception as exc:                      # noqa: BLE001 - the refusal is the result
            results.append(exc)

    threads = [threading.Thread(target=attempt, args=(n,)) for n in (1, 2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    created = [r for r in results if isinstance(r, dict)]
    rejected = [r for r in results if isinstance(r, Exception)]
    s.check("exactly one invitation was created", len(created) == 1, [type(r).__name__ for r in results])
    s.check("the other was refused", len(rejected) == 1 and isinstance(rejected[0], AdminError))
    s.check("the organization is exactly at its limit, never over",
            seats.summary(firm.id)["available"] == 0, seats.summary(firm.id))
    s.check("only one pending invitation exists in the database",
            fetch_one("SELECT count(*) AS n FROM org_invitations WHERE organization_id = %s AND status = 'pending'",
                      [firm.id])["n"] == 1)

    # ---------------------------------------------------------------- lifecycle
    s.section("suspension keeps a seat; offboarding releases one")
    _clear_invitations(firm.id)
    fx.seat_limit(firm, 10)
    clear_cache()
    fx.member(firm, carol, "junior_lawyer")
    before = seats.summary(firm.id)["used"]
    admin.set_member_status(fx.principal(alice, firm), carol.uid, "suspended")
    s.check("a suspended member still holds their seat", seats.summary(firm.id)["used"] == before,
            seats.summary(firm.id))
    s.check("…and is reported as suspended", seats.summary(firm.id)["suspended"] >= 1)
    admin.set_member_status(fx.principal(alice, firm), carol.uid, "active")
    report = admin.offboard(fx.principal(alice, firm), carol.uid, reason="left the firm")
    s.check("offboarding reports what it did", "sessions_revoked" in report)
    s.check("the seat is released", seats.summary(firm.id)["used"] == before - 1, seats.summary(firm.id))
    s.check("the membership row survives for the audit trail",
            fetch_one("SELECT status, seat_status FROM organization_members WHERE organization_id = %s "
                      "AND user_id = %s", [firm.id, carol.id])["seat_status"] == "inactive")

    # ---------------------------------------------------------------- reduction
    s.section("reducing the limit evicts nobody")
    used = seats.summary(firm.id)["used"]
    with db_cursor(commit=True) as cur:
        result = seats.set_limit(cur, firm.id, 1)
    clear_cache()
    s.check("the limit is reduced", seats.summary(firm.id)["purchased"] == 1)
    s.check("the overage is reported", result["over_by"] == used - 1, result)
    s.check("every member is still a member",
            fetch_one("SELECT count(*) AS n FROM organization_members WHERE organization_id = %s "
                      "AND status = 'active'", [firm.id])["n"] >= used - 1)
    s.check("the existing people can still work",
            fx.principal(alice, firm) is not None
            and _can_view_matter(fx, alice, firm))
    s.check("but no new person can be invited",
            isinstance(Suite.raises(_invite, fx, fx.principal(alice, firm), "overlimit"), AdminError))

    # ---------------------------------------------------------------- bringing back
    s.section("a released seat has to be free again to be given back")
    s.check("reactivating into a full organization is refused",
            isinstance(Suite.raises(admin.update_member, fx.principal(alice, firm), carol.uid,
                                    seat_status="active"), AdminError))
    with db_cursor(commit=True) as cur:
        seats.set_limit(cur, firm.id, 20)
    clear_cache()
    admin.update_member(fx.principal(alice, firm), carol.uid, seat_status="active")
    s.check("with room, the seat is given back",
            fetch_one("SELECT seat_status FROM organization_members WHERE organization_id = %s AND user_id = %s",
                      [firm.id, carol.id])["seat_status"] == "active")

    # ---------------------------------------------------------------- expiry
    s.section("an expired invitation stops holding its seat")
    invitation = fx.invitation(firm, fx.external_email("expiring"), expires_in_days=-1)
    s.check("an expired pending invitation is not counted",
            invitation["uid"] is not None
            and seats.summary(firm.id)["pending"] == 0, seats.summary(firm.id))

    # ---------------------------------------------------------------- entitlement
    s.section("the plan decides the ceiling")
    fx.entitle(firm, "individual_monthly", seats=1)
    clear_cache()
    s.check("applying a plan writes its seat limit through", seats.summary(firm.id)["purchased"] == 1)
    s.check("an organization cannot raise its own limit above the plan",
            isinstance(Suite.raises(admin.set_seat_limit, fx.principal(alice, firm), 50), AdminError))
    s.check("…and cannot declare itself unlimited",
            isinstance(Suite.raises(admin.set_seat_limit, fx.principal(alice, firm), None), AdminError))
    s.check("it may lower its own limit", admin.set_seat_limit(fx.principal(alice, firm), 1)["purchased"] == 1)

    s.finish(fx)


def _invite(fx: Fixture, owner, label: str) -> dict:
    return admin.invite(owner, email=fx.external_email(label), role_key="junior_lawyer")


def _clear_invitations(org_id: int) -> None:
    with db_cursor(commit=True) as cur:
        cur.execute("UPDATE org_invitations SET status = 'revoked' WHERE organization_id = %s AND status = 'pending'",
                    [org_id])


def _set_invitation_email(uid: str, email: str) -> None:
    with db_cursor(commit=True) as cur:
        cur.execute("UPDATE org_invitations SET email = %s WHERE invitation_uid::text = %s", [email.lower(), uid])


def _can_view_matter(fx: Fixture, user, firm) -> bool:
    from Backend.authz import engine
    from Backend.db import fetch_all

    rows = fetch_all("SELECT matter_uid::text AS uid FROM workspace_matters WHERE organization_id = %s LIMIT 1",
                     [firm.id])
    if not rows:
        return True
    from Backend.authz import resources as res

    matter = res.matter(rows[0]["uid"])
    return engine.authorize(fx.principal(user, firm), "matter.view", matter).allowed


if __name__ == "__main__":
    main()
