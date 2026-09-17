"""Membership lifecycle: role changes, suspension, seats, end dates, offboarding.

    python Backend/scratchpad/authz_offboarding_check.py

Offboarding is one transaction — membership departed, sessions in that firm
ended, assignments handed over, grants revoked, teams left, external shares
listed (and revoked on request), versions bumped, audited — and the person's
Personal context is untouched. Self-cleaning.
"""
from __future__ import annotations

import authz_http  # noqa: F401  (must be first: authentication on)

from datetime import timedelta

from authz_fixture import Fixture, Suite, _now
from authz_http import Api

from Backend.db import fetch_all, fetch_one

s = Suite("membership lifecycle and offboarding")
fx = Fixture()
api = Api()


def st(r) -> int:
    return r.status_code


try:
    alice = fx.user("Alice")        # owner
    gina = fx.user("Gina")          # admin
    bob = fx.user("Bob")            # leaving
    carol = fx.user("Carol")        # successor
    ivan = fx.user("Ivan")          # junior colleague
    firm = fx.firm("Firm", owner=alice)
    fx.member(firm, gina, "admin")
    fx.member(firm, bob, "senior_lawyer")
    fx.member(firm, carol, "senior_lawyer")
    fx.member(firm, ivan, "junior_lawyer")
    team = fx.team(firm, "Appeals", [bob])
    m1 = fx.matter(firm, alice, "Bob's matter")
    m2 = fx.matter(firm, alice, "Another")
    fx.assign(firm, m1, bob, "responsible")
    fx.assign(firm, m2, bob, "drafter")
    art = fx.artifact(firm, bob, matter=m1, classification="client_shareable")
    personal_art = fx.artifact(bob.personal_id, bob)
    fx.grant(firm, bob, verbs=["view"], scope_type="matter", matter=fx.matter(firm, alice, "Granted"))
    A, G, I = api.as_user(alice, firm), api.as_user(gina, firm), api.as_user(ivan, firm)
    B = api.as_user(bob, firm)
    B_personal = api.as_user(bob)
    share = B.post("/shares", json={"resource_type": "artifact", "resource_uid": art.uid,
                                    "email": fx.external_email("client")})

    # ------------------------------------------------------------ roles
    s.section("roles")
    s.check("a junior cannot change roles", st(I.patch(f"/org/members/{carol.uid}", json={"role": "partner"})) == 403)
    s.check("nobody changes their own role", st(G.patch(f"/org/members/{gina.uid}", json={"role": "partner"})) == 422)
    s.check("an admin cannot make an owner", st(G.patch(f"/org/members/{carol.uid}", json={"role": "owner"})) == 403)
    s.check("the last owner cannot be demoted", st(G.patch(f"/org/members/{alice.uid}", json={"role": "partner"})) == 409)
    s.check("the last owner cannot be suspended",
            st(G.post(f"/org/members/{alice.uid}/status", json={"status": "suspended"})) == 409)
    before = st(I.get(f"/workspaces/{m1.uid}"))
    fx.assign(firm, m1, ivan, "drafter")
    s.check("a role change takes effect on the next request",
            st(G.patch(f"/org/members/{ivan.uid}", json={"role": "intern"})) == 200
            and st(I.get(f"/documents?matter_uid={m1.uid}")) == 200
            and I.get(f"/documents?matter_uid={m1.uid}").json()["results"] == [] and before == 404)
    s.check("…and is audited with before and after", fetch_one(
        "SELECT previous_state->>'role' AS r FROM audit_events WHERE event_type = 'ROLE_CHANGED' "
        "AND target_user_id = %s ORDER BY id DESC LIMIT 1", [ivan.id])["r"] == "junior_lawyer")

    # ------------------------------------------------------------ seats and dates
    s.section("seats, end dates, suspension")
    G.patch(f"/org/members/{ivan.uid}", json={"seat_status": "inactive"})
    s.check("an inactive seat keeps the membership but not the work",
            st(api.as_user(ivan, firm).get(f"/workspaces/{m1.uid}")) == 404)
    G.patch(f"/org/members/{ivan.uid}", json={"seat_status": "active"})
    s.check("re-activating the seat restores it", st(api.as_user(ivan, firm).get(f"/workspaces/{m1.uid}")) == 200)
    G.patch(f"/org/members/{ivan.uid}", json={"ends_at": (_now() - timedelta(minutes=1)).isoformat()})
    s.check("a membership past its end date is over", st(api.as_user(ivan, firm).get(f"/workspaces/{m1.uid}")) == 404)
    G.patch(f"/org/members/{ivan.uid}", json={"clear_ends_at": True})
    I = api.as_user(ivan, firm)
    s.check("clearing the end date restores it", st(I.get(f"/workspaces/{m1.uid}")) == 200)
    r = G.post(f"/org/members/{ivan.uid}/status", json={"status": "suspended", "reason": "check"})
    s.check("suspension is immediate", st(r) == 200 and st(I.get(f"/workspaces/{m1.uid}")) == 401)
    s.check("…and ends the sessions opened in the firm", fetch_one(
        "SELECT count(*) AS n FROM auth_sessions WHERE user_id = %s AND organization_id = %s AND revoked_at IS NULL",
        [ivan.id, firm.id])["n"] == 0)
    G.post(f"/org/members/{ivan.uid}/status", json={"status": "active"})
    s.check("reactivation lets them back in with a new session",
            st(api.as_user(ivan, firm).get(f"/workspaces/{m1.uid}")) == 200)

    # ------------------------------------------------------------ offboarding
    s.section("offboarding")
    I = api.as_user(ivan, firm)   # his earlier session ended with the suspension
    s.check("a member without member.offboard cannot offboard",
            st(I.post(f"/org/members/{bob.uid}/offboard", json={})) == 403)
    s.check("nobody offboards themselves", st(G.post(f"/org/members/{gina.uid}/offboard", json={})) == 422)
    s.check("the successor must be an active member",
            st(G.post(f"/org/members/{bob.uid}/offboard", json={"successor_uid": fx.user("Out").uid})) == 404)
    s.check("bob works normally before", st(B.get(f"/workspaces/{m1.uid}")) == 200 and st(share) == 201)
    r = G.post(f"/org/members/{bob.uid}/offboard",
               json={"successor_uid": carol.uid, "revoke_shares": True, "reason": "left the firm"})
    report = r.json()
    s.check("offboarding reports what it did", st(r) == 200 and report["grants_revoked"] == 1
            and set(report["reassigned"]) == {m1.uid, m2.uid} and report["shares_revoked"] == 1, report)
    s.check("bob's firm session is over", st(B.get(f"/workspaces/{m1.uid}")) == 401)
    s.check("the membership is departed", fetch_one(
        "SELECT status FROM organization_members WHERE organization_id = %s AND user_id = %s",
        [firm.id, bob.id])["status"] == "departed")
    s.check("a new session cannot bring him back into the firm",
            api.as_user(bob, firm).get("/contexts").json()["active"]["uid"] == bob.personal_uid
            and st(api.as_user(bob, firm).get(f"/workspaces/{m1.uid}")) == 404)
    s.check("his assignments were handed to the successor",
            {r["matter_id"] for r in fetch_all(
                "SELECT matter_id FROM matter_assignments WHERE subject_type = 'user' AND subject_id = %s "
                "AND status = 'active'", [carol.id])} >= {m1.id, m2.id})
    s.check("…keeping their roles", fetch_one(
        "SELECT assignment_role FROM matter_assignments WHERE subject_id = %s AND matter_id = %s "
        "AND status = 'active'", [carol.id, m1.id])["assignment_role"] == "responsible")
    s.check("the successor can open the work", st(api.as_user(carol, firm).get(f"/artifacts/{art.uid}")) == 200)
    s.check("the firm keeps the work he created", fetch_one(
        "SELECT organization_id FROM workspace_artifacts WHERE id = %s", [art.id])["organization_id"] == firm.id)
    s.check("his team membership is gone", not fetch_all(
        "SELECT 1 FROM team_members WHERE team_id = %s AND user_id = %s", [team["id"], bob.id]))
    s.check("his external share was revoked", fetch_one(
        "SELECT status FROM resource_shares WHERE share_uid::text = %s", [share.json()["uid"]])["status"] == "revoked")
    s.check("his Personal context is untouched", st(B_personal.get(f"/artifacts/{personal_art.uid}")) == 200
            and B_personal.get("/contexts").json()["active"]["type"] == "personal")
    s.check("…and lists no firm any more",
            [c["type"] for c in B_personal.get("/contexts").json()["contexts"]] == ["personal"])
    s.check("offboarding is audited", fetch_one(
        "SELECT count(*) AS n FROM audit_events WHERE event_type = 'MEMBER_OFFBOARDED' AND target_user_id = %s",
        [bob.id])["n"] == 1)
    s.check("the directory no longer lists him",
            bob.uid not in {m["user_uid"] for m in A.get("/org/members").json()["results"]})
    s.check("re-inviting is possible (a departed member is not 'already a member')",
            st(G.post("/org/invitations", json={"email": bob.email, "role": "junior_lawyer"})) == 201)

    s.section("offboarding without a successor")
    fx.member(firm, fx_dan := fx.user("Dan"), "senior_lawyer")
    fx.assign(firm, m2, fx_dan, "responsible")
    r = G.post(f"/org/members/{fx_dan.uid}/offboard", json={})
    s.check("responsible matters left without anyone are reported for staffing",
            st(r) == 200 and r.json()["unassigned_matters"] == [m2.uid], r.json())
    s.check("…and his assignments ended", not fetch_all(
        "SELECT 1 FROM matter_assignments WHERE subject_id = %s AND status = 'active'", [fx_dan.id]))
except Exception as exc:  # noqa: BLE001
    import traceback

    traceback.print_exc()
    s.check("suite ran to completion", False, f"{type(exc).__name__}: {exc}")

s.finish(fx)
