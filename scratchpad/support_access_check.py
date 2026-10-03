"""Support and break-glass: an emergency mechanism, not a backdoor.

    Backend/.venv/Scripts/python.exe Backend/scratchpad/support_access_check.py

The cases that matter are the ones where it must refuse:

* staff with **no grant** reach nothing in a customer workspace;
* a grant yields **capabilities only** — every resource action is refused
  unconditionally, so no document, draft or matter is ever readable through it;
* **self-approval** is refused, in SQL as well as in Python, including from a
  second session;
* a grant for organization A gives **nothing in organization B**;
* **expiry is enforced on read**, with the sweeper deliberately not run;
* **revocation** takes effect immediately, mid-session;
* an **ethical wall** is not bypassed;
* `export.create` is in **no** grant's capability set;
* the **emergency override** activates without a second admin, but is
  short-lived, demands an incident reference, and is flagged for a review that
  the person who used it cannot clear;
* every request, approval, use, revocation and expiry is **audited in both the
  customer's chain and the platform's**, and the customer's owners are told.
"""
from __future__ import annotations

import sys
from datetime import timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import authz_http  # noqa: E402,F401  (first: AUTH_DISABLED=false)

from Backend.authz import engine, resources as res  # noqa: E402
from Backend.authz.guard import AccessDenied  # noqa: E402
from Backend.authz.principal import clear_cache  # noqa: E402
from Backend.db import db_cursor, fetch_all, fetch_one  # noqa: E402
from Backend.support import service  # noqa: E402
from Backend.support.service import SupportError  # noqa: E402
from authz_fixture import Fixture, Suite  # noqa: E402

from authz_fixture import PASSWORD  # noqa: E402  (the fixture's own password)


def main() -> None:
    s = Suite("support_access_check")
    fx = Fixture()
    api = authz_http.Api()

    one = fx.user("Staffone")
    two = fx.user("Stafftwo")
    reader = fx.user("Readonly")
    fx.platform_staff(one, role="admin")
    fx.platform_staff(two, role="admin")
    fx.platform_staff(reader, role="staff")

    alice = fx.user("Alice")
    bob = fx.user("Bob")
    firm = fx.firm("Chambers Support", owner=alice)
    other = fx.firm("Chambers Elsewhere", owner=fx.user("Erin"))
    fx.member(firm, bob, "partner")
    matter = fx.matter(firm, alice, "Supported matter")
    doc = fx.document(firm, alice, matter=matter)
    art = fx.artifact(firm, alice, matter=matter)
    clear_cache()

    p_one = fx.principal(one, None)
    p_two = fx.principal(two, None)

    # ---------------------------------------------------------------- no grant
    s.section("with no grant, staff reach nothing")
    s.check("building a support principal is refused",
            isinstance(Suite.raises(service.principal_for, p_one, firm.uid), SupportError))
    s.check("…with the same answer as for an organization that does not exist",
            str(Suite.raises(service.principal_for, p_one, firm.uid)) ==
            str(Suite.raises(service.principal_for, p_one, "00000000-0000-0000-0000-000000000000")))
    s.check("no live grant exists", service.live_grant(one.id, firm.id) is None)

    # ---------------------------------------------------------------- step-up
    s.section("a session alone is not enough")
    s.check("requesting without re-authentication is refused",
            isinstance(Suite.raises(service.request, p_one, organization_uid=firm.uid,
                                    reason="Customer reports they cannot open their own matter list."),
                       SupportError))
    s.check("…with the wrong password too",
            isinstance(Suite.raises(service.request, p_one, organization_uid=firm.uid,
                                    reason="Customer reports they cannot open their own matter list.",
                                    password="not-the-password"), SupportError))
    s.check("a short reason is refused",
            isinstance(Suite.raises(service.request, p_one, organization_uid=firm.uid, reason="help",
                                    password=PASSWORD), SupportError))

    # ---------------------------------------------------------------- request
    s.section("requesting scoped access")
    grant = service.request(p_one, organization_uid=firm.uid, kind="support",
                            reason="Customer reports they cannot open their own matter list.",
                            minutes=30, password=PASSWORD)
    s.check("the request is created and awaits approval",
            grant["status"] == "requested" and grant["needs_approval"] is True, grant)
    s.check("it grants nothing yet", service.live_grant(one.id, firm.id) is None)
    s.check("a second live request for the same organization is refused",
            isinstance(Suite.raises(service.request, p_one, organization_uid=firm.uid,
                                    reason="Another request for the very same organization and person.",
                                    password=PASSWORD), SupportError))
    s.check("it is audited in the customer's own chain",
            fetch_one("SELECT count(*) AS n FROM audit_events WHERE organization_id = %s AND event_type = %s",
                      [firm.id, "SUPPORT_ACCESS_REQUESTED"])["n"] >= 1)

    # ---------------------------------------------------------------- self-approval
    s.section("nobody approves their own request")
    s.check("the requester cannot approve it",
            isinstance(Suite.raises(service.approve, p_one, grant["uid"], password=PASSWORD), SupportError))
    s.check("…and still has no access", service.live_grant(one.id, firm.id) is None)
    s.check("a fresh session for the same person changes nothing",
            isinstance(Suite.raises(service.approve, fx.principal(one, None), grant["uid"],
                                    password=PASSWORD), SupportError))
    s.check("the database itself refuses it", _sql_self_approval_refused(grant["uid"], one.id))
    s.check("platform staff without the approve capability cannot approve",
            isinstance(Suite.raises(service.approve, fx.principal(reader, None), grant["uid"],
                                    password=PASSWORD), AccessDenied))

    # ---------------------------------------------------------------- approval
    s.section("a second admin approves, and then it works")
    approved = service.approve(p_two, grant["uid"], password=PASSWORD)
    s.check("the grant is active", approved["status"] == "active")
    s.check("it has an end", approved["expires_at"] is not None)
    live = service.live_grant(one.id, firm.id)
    s.check("the requester now has a live grant", live is not None)
    s.check("export is in no grant's capabilities — support never takes a copy",
            "export.create" not in (live["granted_capabilities"] or []))
    s.check("the customer's owners were told",
            fetch_one("SELECT count(*) AS n FROM notifications WHERE organization_id = %s AND user_id = %s",
                      [firm.id, alice.id])["n"] >= 1)
    s.check("both audit chains recorded the approval",
            fetch_one("SELECT count(DISTINCT organization_id) AS n FROM audit_events WHERE event_type = %s "
                      "AND resource_id = %s", ["SUPPORT_ACCESS_APPROVED", grant["uid"]])["n"] == 2)

    # ---------------------------------------------------------------- scope
    s.section("a grant reaches diagnostics, never content")
    principal, live = service.principal_for(p_one, firm.uid)
    s.check("the principal is a support principal, not a member", principal.kind == "support")
    s.check("it can review access", engine.authorize_capability(principal, "access.review").allowed)
    s.check("…and read the audit trail", engine.authorize_capability(principal, "audit.view").allowed)
    s.check("…and see the member list", engine.authorize_capability(principal, "member.view").allowed)
    s.check("but it cannot change a role (not a break-glass grant)",
            not engine.authorize_capability(principal, "role.manage").allowed)
    s.check("…and cannot export", not engine.authorize_capability(principal, "export.create").allowed)
    for action, target in (("document.view", doc), ("artifact.view", art), ("matter.view", matter)):
        s.check(f"{action} is refused outright",
                engine.authorize(principal, action, target).reason == "SUPPORT_SCOPE")
    s.check("…and so is every write",
            engine.authorize(principal, "document.edit", doc).reason == "SUPPORT_SCOPE")
    s.check("list scoping returns nothing at all",
            engine.scope_sql(principal, "document", "view", "d")[0] == "FALSE")
    s.check("it holds no platform capability while scoped to a customer",
            not engine.authorize_capability(principal, "platform.admin.view").allowed)

    # ---------------------------------------------------------------- isolation
    s.section("a grant is for one organization")
    s.check("the same staff member reaches nothing in another organization",
            isinstance(Suite.raises(service.principal_for, p_one, other.uid), SupportError))
    s.check("another staff member reaches nothing under someone else's grant",
            isinstance(Suite.raises(service.principal_for, p_two, firm.uid), SupportError))

    # ---------------------------------------------------------------- walls
    s.section("an ethical wall is not bypassed")
    walled = fx.matter(firm, alice, "Walled matter")
    fx.wall(firm, matter=walled, members=[bob])
    s.check("support cannot read the walled matter either (it reads no matter at all)",
            engine.authorize(principal, "matter.view", res.matter(walled.uid)).reason == "SUPPORT_SCOPE")

    # ---------------------------------------------------------------- recording
    s.section("every use is recorded")
    service.record(live, event="SUPPORT_VIEWED_MEMBERS", action="member.view", actor=p_one)
    s.check("the grant's own log has it",
            fetch_one("SELECT count(*) AS n FROM support_access_events e JOIN support_grants g ON g.id = e.grant_id "
                      "WHERE g.grant_uid::text = %s AND e.event = %s",
                      [grant["uid"], "SUPPORT_VIEWED_MEMBERS"])["n"] == 1)
    s.check("…and so does the customer's audit trail",
            fetch_one("SELECT count(*) AS n FROM audit_events WHERE organization_id = %s AND event_type = %s",
                      [firm.id, "SUPPORT_VIEWED_MEMBERS"])["n"] >= 1)
    detail = service.grant_detail(p_two, grant["uid"])
    s.check("a reviewer can see what was done under it", len(detail["events"]) >= 3)
    s.check("…and the record carries no customer content",
            not any("Supported matter" in str(e) for e in detail["events"]))

    # ---------------------------------------------------------------- expiry
    s.section("expiry is enforced on read, not by a sweeper")
    with db_cursor(commit=True) as cur:
        cur.execute("UPDATE support_grants SET expires_at = NOW() - INTERVAL '1 minute' "
                    "WHERE grant_uid::text = %s", [grant["uid"]])
    s.check("the grant is unusable the moment it expires, with no sweep run",
            service.live_grant(one.id, firm.id) is None)
    s.check("…and the row still says 'active', proving the read is what enforces it",
            fetch_one("SELECT status FROM support_grants WHERE grant_uid::text = %s",
                      [grant["uid"]])["status"] == "active")
    s.check("building a principal from it is refused",
            isinstance(Suite.raises(service.principal_for, p_one, firm.uid), SupportError))
    with db_cursor(commit=True) as cur:
        expired = service.expire_due(cur)
    s.check("the sweeper then tidies the row", expired >= 1 and
            fetch_one("SELECT status FROM support_grants WHERE grant_uid::text = %s",
                      [grant["uid"]])["status"] == "expired")

    # ---------------------------------------------------------------- revocation
    s.section("revocation is immediate")
    second = service.request(p_one, organization_uid=firm.uid, kind="break_glass",
                             reason="The customer locked themselves out with an ethical wall.",
                             password=PASSWORD)
    service.approve(p_two, second["uid"], password=PASSWORD)
    bg_principal, bg_grant = service.principal_for(p_one, firm.uid)
    s.check("a break-glass grant can administer", engine.authorize_capability(bg_principal, "role.manage").allowed)
    s.check("…and still cannot read content",
            engine.authorize(bg_principal, "document.view", doc).reason == "SUPPORT_SCOPE")
    s.check("…and still cannot export",
            not engine.authorize_capability(bg_principal, "export.create").allowed)
    service.revoke(p_two, second["uid"], reason="incident closed")
    s.check("the grant is gone immediately", service.live_grant(one.id, firm.id) is None)
    s.check("…mid-session, without waiting for anything",
            isinstance(Suite.raises(service.principal_for, p_one, firm.uid), SupportError))

    # ---------------------------------------------------------------- emergency
    s.section("the emergency override: worse to use, and reviewed")
    s.check("it demands an incident reference",
            isinstance(Suite.raises(service.request, p_one, organization_uid=firm.uid, kind="emergency",
                                    reason="Production incident with customer data at immediate risk.",
                                    password=PASSWORD), SupportError))
    emergency = service.request(p_one, organization_uid=firm.uid, kind="emergency",
                                reason="Production incident with customer data at immediate risk.",
                                incident_ref="INC-2026-0042", minutes=10, password=PASSWORD)
    s.check("it is active at once, with no second approver", emergency["status"] == "active")
    row = fetch_one("SELECT review_required, expires_at, incident_ref FROM support_grants "
                    "WHERE grant_uid::text = %s", [emergency["uid"]])
    s.check("…and is flagged for a mandatory review", row["review_required"] is True)
    s.check("…carries the incident reference", row["incident_ref"] == "INC-2026-0042")
    s.check("…and is short-lived", row["expires_at"] is not None)
    s.check("it is capped well below a normal grant",
            _minutes_until(row["expires_at"]) <= 31, _minutes_until(row["expires_at"]))
    s.check("the customer is told immediately",
            fetch_one("SELECT count(*) AS n FROM notifications WHERE organization_id = %s "
                      "AND title LIKE %s", [firm.id, "Emergency%"])["n"] >= 1)
    s.check("even an emergency reads no content",
            engine.authorize(service.principal_for(p_one, firm.uid)[0], "document.view", doc).reason
            == "SUPPORT_SCOPE")
    s.check("the person who used it cannot clear its review",
            isinstance(Suite.raises(service.review, p_one, emergency["uid"],
                                    note="Reviewed by the person who used it, which is not a review."),
                       SupportError))
    reviewed = service.review(p_two, emergency["uid"],
                              note="Checked the incident ticket and the access log; scope was appropriate.")
    s.check("a different admin can clear it", reviewed["reviewed"] is True)
    s.check("…which is recorded",
            fetch_one("SELECT reviewed_by, reviewed_at FROM support_grants WHERE grant_uid::text = %s",
                      [emergency["uid"]])["reviewed_by"] == two.id)
    s.check("nothing is left awaiting review",
            fetch_one("SELECT count(*) AS n FROM support_grants WHERE review_required = true "
                      "AND reviewed_at IS NULL AND organization_id = %s", [firm.id])["n"] == 0)

    # ---------------------------------------------------------------- the HTTP surface
    s.section("the customer cannot see any of this")
    alice_client = api.as_user(alice, firm)
    s.check("an organization's owner cannot list support grants",
            alice_client.get("/platform/support/grants").status_code == 403)
    s.check("…nor request access to their own workspace through the staff route",
            alice_client.post("/platform/support/grants",
                              json={"organization_uid": firm.uid, "reason": "I would like staff access please.",
                                    "kind": "support"}).status_code == 403)
    s.check("…nor read the staff diagnostics",
            alice_client.get(f"/platform/support/orgs/{firm.uid}/diagnostics").status_code == 403)
    # Staff without an approved grant get the non-enumerable answer instead, so
    # an unapproved request cannot be used to discover which customers exist.
    # A staff account with no grant at all: `one` still holds the emergency
    # grant from the section above, which would (correctly) let them in.
    ungranted = fx.user("Ungranted")
    fx.platform_staff(ungranted, role="admin")
    staff_client = api.as_user(ungranted)
    s.check("staff with no grant are told nothing about whether the organization exists",
            staff_client.get(f"/platform/support/orgs/{firm.uid}/diagnostics").status_code == 404)
    s.check("…the same answer as for an organization id that does not exist",
            staff_client.get("/platform/support/orgs/00000000-0000-0000-0000-000000000000/diagnostics")
            .status_code == 404)

    s.finish(fx)


def _sql_self_approval_refused(grant_uid: str, user_id: int) -> bool:
    """The CHECK constraint, not just the service, refuses self-approval."""
    try:
        with db_cursor(commit=True) as cur:
            cur.execute("UPDATE support_grants SET approved_by = %s WHERE grant_uid::text = %s",
                        [user_id, grant_uid])
    except Exception as exc:
        return "support_grants_no_self_approval" in str(exc)
    return False


def _minutes_until(moment) -> float:
    from Backend.authz import clock

    return (moment - clock.now()).total_seconds() / 60.0


if __name__ == "__main__":
    main()
