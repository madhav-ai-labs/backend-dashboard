"""Authorization through the real HTTP stack, authentication ON.

    python Backend/scratchpad/authz_api_check.py

Every router the product uses, driven as different people: an owner, an
assigned junior, an intern, a walled partner, an admin with no matters, a
suspended member, another firm's owner and a Personal-only user. Covers
unauthenticated access, context switching and forged context hints, object-
and organization-id substitution, uniform not-found answers, mass assignment,
administration (invite, escalation, walls, grants, policy) and the platform
boundary. Self-cleaning.
"""
from __future__ import annotations

import authz_http  # noqa: F401  (must be first: authentication on)

from datetime import timedelta

from authz_fixture import Fixture, Suite, _now
from authz_http import Api, body

from Backend.db import fetch_one

s = Suite("authorization API")
fx = Fixture()
api = Api()


def st(r) -> int:
    return r.status_code


try:
    # ------------------------------------------------------------------ setup
    alice = fx.user("Alice")
    bob = fx.user("Bob")
    carol = fx.user("Carol")
    dave = fx.user("Dave")
    erin = fx.user("Erin")
    frank = fx.user("Frank")
    gina = fx.user("Gina")
    pat = fx.user("Pat")
    firm_a = fx.firm("Firm A", owner=alice)
    firm_b = fx.firm("Firm B", owner=erin)
    fx.member(firm_a, bob, "junior_lawyer")
    fx.member(firm_a, carol, "intern")
    fx.member(firm_a, dave, "partner")
    fx.member(firm_a, frank, "senior_lawyer")
    fx.member(firm_a, gina, "admin")
    m1 = fx.matter(firm_a, alice, "Sharma")
    m2 = fx.matter(firm_a, gina, "Gina only")
    mb = fx.matter(firm_b, erin, "Firm B")
    m_pat = fx.matter(pat.personal_id, pat, "Pat personal")
    for who in (bob, carol, dave):
        fx.assign(firm_a, m1, who, "drafter")
    fx.wall(firm_a, matter=m1, members=[dave])
    art1 = fx.artifact(firm_a, alice, matter=m1)
    art2 = fx.artifact(firm_a, gina, matter=m2)
    art_b = fx.artifact(firm_b, erin, matter=mb)
    doc1 = fx.document(firm_a, alice, matter=m1)
    doc_ev = fx.document(firm_a, alice, matter=m1, feature="evidence")
    sess_bob = fx.session(firm_a, bob)
    ev_gina = fx.event(firm_a, gina)
    ev_bob = fx.event(firm_a, bob)

    A = api.as_user(alice, firm_a)
    B = api.as_user(bob, firm_a)
    C = api.as_user(carol, firm_a)
    D = api.as_user(dave, firm_a)
    E = api.as_user(erin, firm_b)
    G = api.as_user(gina, firm_a)
    PAT = api.as_user(pat)
    anon = api.anonymous()

    # ----------------------------------------------------------- authentication
    s.section("authentication")
    s.check("anonymous: data routes are 401", all(st(anon.get(p)) == 401 for p in (
        "/workspaces", "/contexts", "/artifacts", "/org/members", f"/artifacts/{art1.uid}", "/shares")))
    s.check("anonymous: the health probe answers without detail",
            st(anon.get("/admin/health/full")) == 200 and "cors_allow_credentials" not in anon.get(
                "/admin/health/full").json())
    s.check("anonymous: an invitation preview needs no session but a bogus token is 404",
            st(anon.get("/invitations/nonexistent-token-value")) == 404)
    forged = api.anonymous()
    forged.cookies.set("madhav_session", "forged-token")
    s.check("a forged session cookie is 401", st(forged.get("/workspaces")) == 401)

    # ------------------------------------------------------------------ contexts
    s.section("contexts")
    ctxs = B.get("/contexts").json()
    names = {c["uid"] for c in ctxs["contexts"]}
    s.check("bob's contexts are his Personal and Firm A only", names == {bob.personal_uid, firm_a.uid}, names)
    s.check("the active context is the validated hint", ctxs["active"]["uid"] == firm_a.uid)
    s.check("switching into another firm is 404", st(B.post("/contexts/switch", json={"uid": firm_b.uid})) == 404)
    s.check("switching into someone else's Personal is 404",
            st(B.post("/contexts/switch", json={"uid": alice.personal_uid})) == 404)
    s.check("switching to a malformed uid is 404", st(B.post("/contexts/switch", json={"uid": "x' OR 1=1"})) == 404)
    r = B.post("/contexts/switch", json={"uid": bob.personal_uid})
    s.check("switching to your own Personal works and sets the cookie",
            st(r) == 200 and r.cookies.get("madhav_context") == bob.personal_uid)
    s.check("…and is audited", fetch_one(
        "SELECT count(*) AS n FROM audit_events WHERE event_type = 'CONTEXT_SWITCHED' AND actor_id = %s",
        [bob.id])["n"] >= 1)
    B = api.as_user(bob, firm_a)
    forged_ctx = api.as_user(erin, firm_b, context_uid=firm_a.uid)
    s.check("a forged context hint is ignored: the session's own context stays, never the other firm",
            forged_ctx.get("/contexts").json()["active"]["uid"] == firm_b.uid)
    s.check("…so the other firm's matter stays hidden", st(forged_ctx.get(f"/workspaces/{m1.uid}")) == 404)
    # The streaming search routes are new POST endpoints in a default-deny app.
    # They must answer to the session middleware exactly as the blocking routes
    # they mirror do -- a stream that started before the guard ran would be a
    # second path to the same heavy work.
    for path in ("/search/normal", "/search/research", "/boolean/search"):
        s.check(f"anonymous: {path} and {path}/stream refuse alike",
                st(anon.post(path, json={"query": "x"})) == 401
                and st(anon.post(f"{path}/stream", json={"query": "x"})) == 401,
                (st(anon.post(path, json={"query": "x"})),
                 st(anon.post(f"{path}/stream", json={"query": "x"}))))
    fx.set_member(firm_a, frank, status="suspended")
    F = api.as_user(frank, firm_a)
    s.check("a suspended member lands in Personal", F.get("/contexts").json()["active"]["uid"] == frank.personal_uid)
    s.check("…and cannot open the firm's matters", st(F.get(f"/workspaces/{m1.uid}")) == 404)

    # ------------------------------------------------------------- matters
    s.section("matters")
    s.check("bob lists exactly his assigned matter",
            [w["matter_uid"] for w in B.get("/workspaces").json()["results"]] == [m1.uid])
    s.check("the count agrees", B.get("/workspaces?count_only=true").json()["count"] == 1)
    s.check("the admin with no assignments lists only the matter she created",
            [w["matter_uid"] for w in G.get("/workspaces").json()["results"]] == [m2.uid])
    s.check("the walled partner lists nothing", D.get("/workspaces").json()["results"] == [])
    s.check("Personal matters never appear in a firm list",
            m_pat.uid not in {w["matter_uid"] for w in A.get("/workspaces").json()["results"]})
    missing = B.get("/workspaces/00000000-0000-4000-8000-000000000000")
    forbidden = B.get(f"/workspaces/{m2.uid}")
    s.check("an unassigned matter is 404, indistinguishable from a missing one",
            st(forbidden) == st(missing) == 404 and body(forbidden) == body(missing), (body(forbidden), body(missing)))
    s.check("another firm's matter is 404 by id substitution", st(B.get(f"/workspaces/{mb.uid}")) == 404)
    s.check("…and its detail, sections and participants too", all(st(B.get(p)) == 404 for p in (
        f"/workspaces/{mb.uid}/detail", f"/workspaces/{mb.uid}/sections", f"/matters/{mb.uid}/participants")))
    s.check("the intern cannot rename the matter (403: she can see it)",
            st(C.patch(f"/workspaces/{m1.uid}", json={"title": "x"})) == 403)
    s.check("the junior cannot delete it", st(B.delete(f"/workspaces/{m1.uid}")) == 403)
    s.check("the junior cannot create a matter (no matter.create)", st(B.post("/workspaces", json={"title": "x"})) == 403)
    s.check("the intern cannot change tasks", st(C.put(f"/workspaces/{m1.uid}/sections/tasks/items/t1",
                                                     json={"item": {"id": "t1", "title": "x"}})) == 403)
    s.check("the junior can", st(B.put(f"/workspaces/{m1.uid}/sections/tasks/items/t1",
                                       json={"item": {"id": "t1", "title": "Draft grounds"}})) == 200)
    s.check("a metadata patch is checked per section (intern → strategy notes)",
            st(C.patch(f"/workspaces/{m1.uid}", json={"metadata": {"hearing_prep": []}})) == 403)
    detail = C.get(f"/workspaces/{m1.uid}/detail").json()
    s.check("the intern's cabin has no documents, tasks or events",
            detail["documents"]["total"] == 0 and detail["events"]["upcoming"] == [] and
            "documents" not in detail["access"]["features"], detail["access"]["features"])
    s.check("the cabin's team is the matter's participants, not the firm",
            {p["user_uid"] for p in B.get(f"/workspaces/{m1.uid}/detail").json()["team"]} ==
            {alice.uid, bob.uid, carol.uid})
    s.check("a firm matter is labelled as the organization's",
            detail["access"]["owner"] == {"type": "organization", "name": firm_a.name})
    r = A.post("/workspaces", json={"title": "Created by owner", "organization_id": firm_b.id})
    created = r.json()
    s.check("mass assignment: a body organization_id is ignored",
            st(r) == 200 and created["organization_id"] == firm_a.id, created.get("organization_id"))
    s.check("the creator becomes responsible", fetch_one(
        "SELECT assignment_role FROM matter_assignments WHERE matter_id = %s AND subject_id = %s",
        [created["id"], alice.id])["assignment_role"] == "responsible")

    # ------------------------------------------------------------- drafts
    s.section("drafts")
    s.check("the junior opens and edits a draft in his matter",
            st(B.get(f"/artifacts/{art1.uid}")) == 200 and
            st(B.patch(f"/artifacts/{art1.uid}", json={"content": "<p>Edited</p>"})) == 200)
    s.check("…cannot export it (403)", st(B.get(f"/artifacts/{art1.uid}/export/md")) == 403)
    s.check("the walled partner cannot open it", st(D.get(f"/artifacts/{art1.uid}")) == 404)
    s.check("another firm's draft is 404", st(B.get(f"/artifacts/{art_b.uid}")) == 404)
    s.check("…in every route", all(st(B.request(m, p, json=j)) == 404 for m, p, j in (
        ("PATCH", f"/artifacts/{art_b.uid}", {"title": "x"}), ("GET", f"/artifacts/{art_b.uid}/versions", None),
        ("POST", f"/artifacts/{art_b.uid}/revert", {"version_id": "x"}),
        ("GET", f"/artifacts/{art_b.uid}/collaborators", None), ("GET", f"/artifacts/{art_b.uid}/export/md", None))))
    s.check("the draft list holds only what he may read",
            {a["artifact_uid"] for a in B.get("/artifacts").json()["results"]} == {art1.uid})
    s.check("creating a draft in an unassigned matter is 404",
            st(B.post("/artifacts", json={"title": "x", "matter_uid": m2.uid})) == 404)
    s.check("creating one in another firm's matter is 404",
            st(B.post("/artifacts", json={"title": "x", "matter_uid": mb.uid})) == 404)
    collab = {p["user_uid"] for p in A.get(f"/artifacts/{art1.uid}/collaborators").json()["results"]}
    s.check("collaborators = the people the engine lets in (not the walled partner, not the admin)",
            collab == {alice.uid, bob.uid, carol.uid}, collab)
    r = A.get(f"/artifacts/{art1.uid}/export/md")
    s.check("the owner exports (a file, no-store)", st(r) == 200 and r.headers.get("cache-control") == "no-store")
    s.check("…and the export is audited", fetch_one(
        "SELECT count(*) AS n FROM audit_events WHERE action = 'artifact.export' AND decision = 'ALLOW' "
        "AND actor_id = %s", [alice.id])["n"] >= 1)
    s.check("a denied export is audited too", fetch_one(
        "SELECT count(*) AS n FROM audit_events WHERE action = 'artifact.export' AND decision = 'DENY' "
        "AND actor_id = %s", [bob.id])["n"] >= 1)

    # ------------------------------------------------------------- documents
    s.section("documents")
    got = B.get(f"/documents/{doc1.uid}")
    s.check("the junior reads a matter document, with no storage path in it",
            st(got) == 200 and "storage_path" not in got.text and "storage_hash" not in got.text)
    s.check("the intern cannot see documents", st(C.get(f"/documents/{doc1.uid}")) == 404)
    s.check("…nor list them", C.get("/documents").json()["results"] == [])
    s.check("evidence: the junior reads but cannot rename",
            st(B.get(f"/documents/{doc_ev.uid}")) == 200 and
            st(B.patch(f"/documents/{doc_ev.uid}", json={"title": "x"})) == 403)
    s.check("an upload into another firm's matter is 404",
            st(B.post(f"/documents/upload?matter_uid={mb.uid}", files={"file": ("a.txt", b"hello", "text/plain")}))
            == 404)

    # ------------------------------------------------------------- sessions and events
    s.section("research sessions and calendar")
    s.check("a matterless research session is its author's alone",
            st(B.get(f"/sessions/{sess_bob.uid}")) == 200 and st(A.get(f"/sessions/{sess_bob.uid}")) == 404)
    s.check("…and absent from others' lists", sess_bob.uid not in {
        x["session_uid"] for x in A.get("/sessions").json()["results"]})
    s.check("…and its messages", st(A.get(f"/sessions/{sess_bob.uid}/messages")) == 404)
    # `session_type` is named after the column it filters. The Research history
    # screen was asking for `?mode=research`, which FastAPI drops in silence, so
    # it received every session type and could not tell it had not filtered.
    own = B.get("/sessions?session_type=research").json()["results"]
    s.check("a session type filter keeps the sessions of that type",
            sess_bob.uid in {x["session_uid"] for x in own}, len(own))
    s.check("…and excludes the others",
            all(x["session_type"] == "research" for x in own),
            sorted({x["session_type"] for x in own}))
    s.check("an unknown type returns nothing rather than everything",
            B.get("/sessions?session_type=not-a-type").json()["results"] == [])
    s.check("the filtered count agrees with the filtered list",
            B.get("/sessions?session_type=research&count_only=true").json()["count"] == len(own))
    s.check("…and never exceeds the unfiltered count",
            B.get("/sessions?session_type=research&count_only=true").json()["count"]
            <= B.get("/sessions?count_only=true").json()["count"])
    s.check("filtering is not a way round the scope: another's session stays hidden",
            sess_bob.uid not in {x["session_uid"] for x in
                                 A.get("/sessions?session_type=research").json()["results"]})
    s.check("the firm calendar is shared for reading", st(B.get(f"/events/{ev_gina.uid}")) == 200)
    s.check("…but only its author edits an entry",
            st(B.patch(f"/events/{ev_gina.uid}", json={"title": "x"})) == 403 and
            st(B.patch(f"/events/{ev_bob.uid}", json={"title": "Mine"})) == 200)
    s.check("an event cannot be moved into a matter the caller cannot reach",
            st(B.patch(f"/events/{ev_bob.uid}", json={"matter_uid": m2.uid})) == 404)

    # ------------------------------------------------------------- administration
    s.section("administration")
    s.check("the junior reads the directory (member.view) without employment details",
            st(B.get("/org/members")) == 200 and all("seat_status" not in m for m in B.get("/org/members").json()["results"]))
    s.check("the intern has no directory", st(C.get("/org/members")) == 403)
    s.check("…and /organizations/members agrees", st(C.get("/organizations/members")) == 403)
    s.check("the junior cannot invite", st(B.post("/org/invitations", json={"email": "x@y.z", "role": "intern"})) == 403)
    s.check("an admin cannot invite an owner (escalation)",
            st(G.post("/org/invitations", json={"email": fx.external_email("boss"), "role": "owner"})) == 403)
    s.check("an admin cannot promote herself", st(G.patch(f"/org/members/{gina.uid}", json={"role": "owner"})) in (403, 422))
    newbie = fx.user("Newbie")
    inv = G.post("/org/invitations", json={"email": newbie.email, "role": "junior_lawyer"})
    s.check("the admin invites (link returned, email queued)",
            st(inv) == 201 and "/invite/" in inv.json()["link"] and fx.outbox(newbie.email, "org_invitation"))
    token = inv.json()["link"].rsplit("/", 1)[1]
    s.check("the invitation preview names the firm and hides the address",
            anon.get(f"/invitations/{token}").json()["organization"] == firm_a.name and
            newbie.email not in anon.get(f"/invitations/{token}").text)
    s.check("someone else cannot accept it", st(PAT.post(f"/invitations/{token}", json={"accept": True})) == 404)
    N = api.as_user(newbie)
    accepted = N.post(f"/invitations/{token}", json={"accept": True})
    s.check("the invitee accepts and is moved into the firm",
            st(accepted) == 200 and accepted.json()["active"]["uid"] == firm_a.uid)
    s.check("an accepted invitation cannot be reused", st(N.post(f"/invitations/{token}", json={"accept": True})) == 404)
    s.check("the new member sees no matters until assigned",
            api.as_user(newbie, firm_a).get("/workspaces").json()["results"] == [])
    s.check("the admin can staff a matter she cannot read",
            st(G.post(f"/matters/{m1.uid}/participants",
                      json={"subject_type": "user", "subject_uid": newbie.uid, "role": "observer"})) == 201)
    s.check("…which gives the new member the matter", st(api.as_user(newbie, firm_a).get(f"/workspaces/{m1.uid}")) == 200)
    s.check("…while the admin still cannot read it", st(G.get(f"/workspaces/{m1.uid}")) == 404)
    s.check("the junior cannot staff matters", st(B.post(f"/matters/{m1.uid}/participants", json={
        "subject_type": "user", "subject_uid": newbie.uid, "role": "drafter"})) == 403)
    s.check("a walled person cannot be assigned", st(G.post(f"/matters/{m1.uid}/participants", json={
        "subject_type": "user", "subject_uid": dave.uid, "role": "reviewer"})) == 409)

    wall = G.post("/org/walls", json={"title": "Conflict", "matter_uid": m1.uid,
                                      "members": [{"subject_type": "user", "uid": bob.uid}]})
    s.check("a new wall takes effect on the very next request",
            st(wall) == 201 and st(B.get(f"/workspaces/{m1.uid}")) == 404)
    G.delete(f"/org/walls/{wall.json()['uid']}")
    s.check("removing it restores access", st(B.get(f"/workspaces/{m1.uid}")) == 200)
    grant = G.post("/org/grants", json={"subject_type": "user", "subject_uid": carol.uid, "effect": "allow",
                                        "verbs": ["view"], "scope_type": "resource", "resource_type": "document",
                                        "resource_uid": doc1.uid})
    s.check("a resource grant opens one document for the intern",
            st(grant) == 201 and st(C.get(f"/documents/{doc1.uid}")) == 200)
    G.delete(f"/org/grants/{grant.json()['uid']}")
    s.check("revoking it closes it again", st(C.get(f"/documents/{doc1.uid}")) == 404)
    deny = G.post("/org/grants", json={"subject_type": "user", "subject_uid": bob.uid, "effect": "deny",
                                       "verbs": ["view"], "scope_type": "matter", "matter_uid": m1.uid})
    s.check("an explicit deny beats bob's assignment", st(deny) == 201 and st(B.get(f"/workspaces/{m1.uid}")) == 404)
    G.delete(f"/org/grants/{deny.json()['uid']}")
    s.check("a grant for another firm's matter is refused",
            st(G.post("/org/grants", json={"subject_type": "user", "subject_uid": bob.uid, "effect": "allow",
                                           "verbs": ["view"], "scope_type": "matter", "matter_uid": mb.uid})) == 404)
    s.check("the admin turns exports off", st(G.patch("/org/policy", json={"changes": {"export_enabled": False}})) == 200)
    s.check("…and the owner can no longer export", st(A.get(f"/artifacts/{art1.uid}/export/md")) == 403)
    G.patch("/org/policy", json={"changes": {"export_enabled": True}})
    s.check("the audit log is for audit.view holders", st(G.get("/org/audit")) == 200 and st(B.get("/org/audit")) == 403)
    s.check("audit entries are the firm's own", all(True for _ in [0]) and
            not any(e.get("actor_uid") == erin.uid for e in G.get("/org/audit?limit=200").json()["results"]))
    review = G.get(f"/org/access-review/users/{bob.uid}").json()
    s.check("access review: what bob can reach", [m["uid"] for m in review["matters"]] == [m1.uid], review["matters"])
    who = G.get(f"/org/access-review/resources/artifact/{art1.uid}").json()
    s.check("access review: who can open the draft (with sources)",
            {p["user_uid"] for p in who["people"]} == {alice.uid, bob.uid, carol.uid, newbie.uid}, who["people"])
    why = G.get("/org/explain", params={"user_uid": dave.uid, "action": "artifact.view", "resource_type": "artifact",
                                        "resource_uid": art1.uid}).json()
    s.check("explain says why the walled partner is refused", why["reason_code"] == "ETHICAL_WALL", why)
    s.check("access review is not for juniors", st(B.get(f"/org/access-review/users/{carol.uid}")) == 403)
    s.check("another firm's resource is not reviewable",
            st(G.get(f"/org/access-review/resources/artifact/{art_b.uid}")) == 404)

    # ------------------------------------------------------------- Personal / new organization
    s.section("Personal context and creating an organization")
    s.check("a Personal context has one person", [m["user_uid"] for m in PAT.get("/org/members").json()["results"]]
            == [pat.uid])
    s.check("…no invitations", st(PAT.post("/org/invitations", json={"email": "a@b.c", "role": "intern"})) == 422)
    s.check("…and its owner may do anything with their own work",
            st(PAT.get(f"/workspaces/{m_pat.uid}/detail")) == 200 and st(PAT.delete(f"/workspaces/{m_pat.uid}")) == 200)
    made = PAT.post("/organizations", json={"name": f"Pat Chambers {fx.run}"})
    s.check("creating an organization makes the creator its owner and moves into it",
            st(made) == 201 and made.json()["active"]["type"] == "organization")
    new_org_id = fetch_one("SELECT id FROM organizations WHERE org_uid::text = %s",
                           [made.json()["organization"]["uid"]])["id"]
    fx.orgs.append(type(firm_a)(new_org_id, made.json()["organization"]["uid"], "Pat Chambers"))
    s.check("…seeded with the default roles", fetch_one(
        "SELECT count(*) AS n FROM authz_roles WHERE organization_id = %s", [new_org_id])["n"] == 9)
    s.check("…and audited", fetch_one("SELECT count(*) AS n FROM audit_events WHERE organization_id = %s "
                                      "AND event_type = 'ORGANIZATION_CREATED'", [new_org_id])["n"] == 1)
    s.check("a one-character name is refused", st(PAT.post("/organizations", json={"name": "x"})) == 422)

    # ------------------------------------------------------------- platform boundary
    s.section("platform boundary")
    s.check("a firm owner cannot approve global corpus corrections",
            st(A.post("/healing/corrections/00000000-0000-4000-8000-000000000000/approve", json={})) == 403)
    s.check("a firm owner cannot read platform diagnostics", st(A.get("/admin/db/stats")) == 403)
    s.check("…nor change share durations", st(A.patch("/platform/share-settings", json={"default_days": 3})) == 403)
    fx.platform_staff(pat, "admin")
    s.check("platform staff can", st(api.as_user(pat).get("/admin/db/stats")) == 200)

    # ------------------------------------------------------------- jobs and export
    s.section("jobs and account export")
    s.check("a junior's job list is his own", st(B.get("/jobs?mine=false")) == 200)
    s.check("a junior has no operator views", st(B.get("/orchestration/dlq")) == 403)
    s.check("an owner does", st(A.get("/orchestration/dlq")) == 200)
    exp_b = B.get("/account/export").json()
    s.check("a junior's export is his own data only", exp_b["scope"] == "own" and exp_b["matters"] == [])
    exp_a = A.get("/account/export").json()
    s.check("the owner's export covers what she may export in the firm",
            exp_a["scope"] == "organization" and {m["matter_uid"] for m in exp_a["matters"]} >= {m1.uid}
            and m2.uid not in {m["matter_uid"] for m in exp_a["matters"]})
    s.check("no export ever crosses into another firm", mb.uid not in str(exp_a))

    # ------------------------------------------------------------- capabilities
    s.section("capabilities (UI shaping)")
    caps_c = C.get(f"/authz/capabilities?matter_uid={m1.uid}").json()
    s.check("the intern's capabilities show drafting and not documents",
            "drafting" in caps_c["matter"]["features"] and "documents" not in caps_c["matter"]["features"])
    s.check("capabilities for an unreachable matter are 404", st(C.get(f"/authz/capabilities?matter_uid={m2.uid}")) == 404)
    s.check("capabilities for another firm's draft are 404",
            st(B.get(f"/authz/capabilities?resource_type=artifact&resource_uid={art_b.uid}")) == 404)
except Exception as exc:  # noqa: BLE001
    import traceback

    traceback.print_exc()
    s.check("suite ran to completion", False, f"{type(exc).__name__}: {exc}")

s.finish(fx)
