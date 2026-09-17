"""The authorization audit trail: complete, structured, tamper-evident, scoped.

    python Backend/scratchpad/authz_audit_check.py

Self-cleaning.
"""
from __future__ import annotations

import authz_http  # noqa: F401  (must be first: authentication on)

from authz_fixture import Fixture, Suite
from authz_http import Api

from Backend.authz import audit as authz_audit, engine
from Backend.db import db_cursor, fetch_all, fetch_one
from Backend.orchestration import audit as audit_stream

s = Suite("authorization audit")
fx = Fixture()
api = Api()


def st(r) -> int:
    return r.status_code


def last(org_id: int, event: str) -> dict | None:
    return fetch_one("SELECT * FROM audit_events WHERE organization_id = %s AND event_type = %s ORDER BY id DESC "
                     "LIMIT 1", [org_id, event])


try:
    alice = fx.user("Alice")
    gina = fx.user("Gina")
    bob = fx.user("Bob")
    joiner = fx.user("Joiner")
    erin = fx.user("Erin")
    firm = fx.firm("Firm", owner=alice)
    firm_b = fx.firm("Firm B", owner=erin)
    fx.member(firm, gina, "admin")
    fx.member(firm, bob, "junior_lawyer")
    m1 = fx.matter(firm, alice, "Audited")
    art = fx.artifact(firm, alice, matter=m1)
    A, G, B, E = (api.as_user(alice, firm), api.as_user(gina, firm), api.as_user(bob, firm),
                  api.as_user(erin, firm_b))

    s.section("every security change is recorded, with structure")
    s.check("creating the organization", last(firm.id, "ORGANIZATION_CREATED") is not None)
    inv = G.post("/org/invitations", json={"email": joiner.email, "role": "intern"}).json()
    ev = last(firm.id, "MEMBER_INVITED")
    s.check("an invitation — actor, action, new state",
            ev and ev["actor_id"] == gina.id and ev["action"] == "member.invite"
            and ev["new_state"]["role"] == "intern" and ev["actor_type"] == "human", ev)
    api.as_user(joiner).post(f"/invitations/{inv['link'].rsplit('/', 1)[1]}", json={"accept": True})
    ev = last(firm.id, "ORGANIZATION_MEMBER_ADDED")
    s.check("a member joining — target user", ev and ev["target_user_id"] == joiner.id)
    G.patch(f"/org/members/{bob.uid}", json={"role": "clerk"})
    ev = last(firm.id, "ROLE_CHANGED")
    s.check("a role change — previous and new", ev and ev["previous_state"]["role"] == "junior_lawyer"
            and ev["new_state"]["role"] == "clerk" and ev["target_user_id"] == bob.id)
    G.post(f"/matters/{m1.uid}/participants", json={"subject_type": "user", "subject_uid": bob.uid, "role": "drafter"})
    ev = last(firm.id, "CASE_ASSIGNMENT_CHANGED")
    s.check("an assignment — matter id and target", ev and ev["matter_id"] == m1.id and ev["target_user_id"] == bob.id)
    g = G.post("/org/grants", json={"subject_type": "user", "subject_uid": bob.uid, "effect": "deny", "verbs": ["edit"],
                                    "scope_type": "matter", "matter_uid": m1.uid, "reason": "conflict check"}).json()
    ev = last(firm.id, "PERMISSION_CHANGED")
    s.check("a deny — effect, verbs and reason", ev and ev["new_state"]["effect"] == "deny"
            and ev["metadata"].get("reason") == "conflict check")
    G.delete(f"/org/grants/{g['uid']}")
    w = G.post("/org/walls", json={"title": "Wall", "matter_uid": m1.uid,
                                   "members": [{"subject_type": "user", "uid": joiner.uid}]}).json()
    s.check("a wall created", last(firm.id, "ETHICAL_WALL_CREATED") is not None)
    G.delete(f"/org/walls/{w['uid']}")
    s.check("…and removed", last(firm.id, "ETHICAL_WALL_REMOVED") is not None)
    G.patch("/org/policy", json={"changes": {"self_approval_allowed": True}, "reason": "small firm"})
    ev = last(firm.id, "POLICY_CHANGED")
    s.check("a policy change — versioned", ev and ev["policy_version"] == 2
            and ev["previous_state"]["self_approval_allowed"] is False)
    G.post("/org/teams", json={"name": "Writs"})
    s.check("a team created", last(firm.id, "TEAM_CREATED") is not None)
    A.post("/contexts/switch", json={"uid": firm.uid})
    s.check("a context switch", last(firm.id, "CONTEXT_SWITCHED") is not None)
    A.get(f"/artifacts/{art.uid}/export/md")
    ev = fetch_one("SELECT * FROM audit_events WHERE organization_id = %s AND action = 'artifact.export' "
                   "AND decision = 'ALLOW' ORDER BY id DESC LIMIT 1", [firm.id])
    s.check("a sensitive allow (export) — decision and source", ev and ev["permission_source"]
            and ev["resource_type"] == "artifact")
    A.get("/account/export")
    s.check("an account export", last(firm.id, "EXPORT_CREATED") is not None)

    s.section("denials")
    B.get(f"/artifacts/{art.uid}/export/md")
    ev = fetch_one("SELECT * FROM audit_events WHERE organization_id = %s AND actor_id = %s AND decision = 'DENY' "
                   "ORDER BY id DESC LIMIT 1", [firm.id, bob.id])
    s.check("a denial carries its reason code (only in the audit trail)",
            ev and ev["reason_code"] in ("ACTION_NOT_PERMITTED", "MATTER_ACCESS_REQUIRED") and ev["action"])
    count = lambda: fetch_one("SELECT count(*) AS n FROM audit_events WHERE actor_id = %s AND decision = 'DENY'",  # noqa: E731
                              [bob.id])["n"]
    n = count()
    for _ in range(5):
        B.get(f"/artifacts/{art.uid}/export/md")
    s.check("identical denials within a minute are recorded once", count() == n)
    E.get(f"/artifacts/{art.uid}")
    ev = fetch_one("SELECT * FROM audit_events WHERE actor_id = %s AND decision = 'DENY' ORDER BY id DESC LIMIT 1",
                   [erin.id])
    s.check("a cross-firm probe is recorded in the prober's firm, without the target",
            ev and ev["organization_id"] == firm_b.id and ev["resource_id"] is None and ev["matter_id"] is None)
    decision = engine.authorize(fx.principal(bob, firm), "artifact.delete", __import__(
        "Backend.authz.resources", fromlist=["x"]).artifact(art.uid))
    before = fetch_one("SELECT count(*) AS n FROM audit_events")["n"]
    authz_audit.decision(fx.principal(bob, firm), decision)
    authz_audit.decision(fx.principal(bob, firm), decision)
    s.check("the recorder never raises and de-duplicates", fetch_one("SELECT count(*) AS n FROM audit_events")["n"]
            - before == 1)

    s.section("reading the trail")
    page = G.get("/org/audit?limit=5").json()
    s.check("the audit log pages", len(page["results"]) == 5 and page["next_before"])
    nxt = G.get(f"/org/audit?limit=5&before_id={page['next_before']}").json()
    s.check("…without overlap", not {e["id"] for e in page["results"]} & {e["id"] for e in nxt["results"]})
    denies = G.get("/org/audit?decision=DENY&limit=200").json()["results"]
    s.check("filtering by decision", denies and all(e["decision"] == "DENY" for e in denies))
    mine = G.get(f"/org/audit?actor_uid={gina.uid}&limit=200").json()["results"]
    s.check("filtering by actor", mine and all(e["actor_uid"] == gina.uid for e in mine))
    s.check("filtering by action", all(e["action"] == "member.invite" or e["event_type"] == "member.invite"
                                       for e in G.get("/org/audit?action=member.invite").json()["results"]))
    s.check("the trail is the firm's own", all(e["actor_uid"] != erin.uid
                                               for e in G.get("/org/audit?limit=200").json()["results"]))
    s.check("no audit access without audit.view", st(B.get("/org/audit")) == 403)
    s.check("another firm cannot read it", not any(e["actor_uid"] in (alice.uid, gina.uid)
                                                   for e in E.get("/org/audit?limit=200").json()["results"]))

    s.section("tamper evidence")
    s.check("the firm's hash chain verifies", audit_stream.verify_chain(firm.id)["ok"] is True)
    s.check("the other firm's chain verifies", audit_stream.verify_chain(firm_b.id)["ok"] is True)
    refused = None
    try:
        with db_cursor(commit=True) as cur:
            cur.execute("UPDATE audit_events SET reason_code = 'EDITED' WHERE organization_id = %s", [firm.id])
    except Exception as exc:  # noqa: BLE001
        refused = exc
    s.check("audit rows cannot be edited", refused is not None and "append-only" in str(refused))
    rows = fetch_all("SELECT id FROM audit_events WHERE organization_id = %s ORDER BY id", [firm.id])
    target = rows[len(rows) // 2]["id"]
    with db_cursor(commit=True) as cur:
        cur.execute("SET LOCAL madhav.audit_maintenance = 'on'")
        cur.execute("UPDATE audit_events SET new_state = '{\"role\": \"owner\"}'::jsonb WHERE id = %s", [target])
    result = audit_stream.verify_chain(firm.id)
    s.check("a tampered structured field is caught at exactly that row",
            result["ok"] is False and result["first_bad_id"] == target, result)
except Exception as exc:  # noqa: BLE001
    import traceback

    traceback.print_exc()
    s.check("suite ran to completion", False, f"{type(exc).__name__}: {exc}")

s.finish(fx)
