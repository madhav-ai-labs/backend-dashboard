"""The authorization engine: precedence, invariants, list scoping.

    python Backend/scratchpad/authz_engine_check.py

Runs against the real database with a self-cleaning fixture (two firms, a
dozen people, matters, documents, drafts, sessions, events, teams, grants,
denies, walls). Nothing it creates survives the run.
"""
from __future__ import annotations

import random
from datetime import timedelta

from authz_fixture import Fixture, Suite, _now

from Backend.authz import engine, registry, resources as res
from Backend.authz.principal import (ANONYMOUS, bump_versions, clear_cache, context_is_usable, resolve_context,
                                     service_principal)
from Backend.db import db_cursor, fetch_all, fetch_one

s = Suite("authorization engine")
fx = Fixture()


def allowed(p, action, r) -> bool:
    return engine.authorize(p, action, r).allowed


def reason(p, action, r) -> str:
    return engine.authorize(p, action, r).reason


try:
    # ------------------------------------------------------------------ setup
    alice = fx.user("Alice")        # owns Firm A
    bob = fx.user("Bob")            # junior lawyer
    carol = fx.user("Carol")        # intern
    dave = fx.user("Dave")          # partner, walled out of the wall matter
    erin = fx.user("Erin")          # Firm B only
    frank = fx.user("Frank")        # suspended in A
    gina = fx.user("Gina")          # admin in A
    hank = fx.user("Hank")          # reviewer, member of a team
    ivy = fx.user("Ivy")            # left the firm (ends_at in the past)
    firm_a = fx.firm("Firm A", owner=alice)
    firm_b = fx.firm("Firm B", owner=erin)
    fx.member(firm_a, bob, "junior_lawyer")
    fx.member(firm_a, carol, "intern")
    fx.member(firm_a, dave, "partner")
    fx.member(firm_a, frank, "senior_lawyer", status="suspended")
    fx.member(firm_a, gina, "admin")
    fx.member(firm_a, hank, "reviewer")
    fx.member(firm_a, ivy, "senior_lawyer", ends_at=_now() - timedelta(hours=1))
    team = fx.team(firm_a, "Litigation", [hank])

    m_alice = fx.matter(firm_a, alice, "Alice matter")              # alice responsible
    m_gina = fx.matter(firm_a, gina, "Gina matter")                 # gina responsible
    m_secret = fx.matter(firm_a, alice, "Restricted", classification="highly_restricted")
    m_wall = fx.matter(firm_a, alice, "Walled")
    m_b = fx.matter(firm_b, erin, "Firm B matter")
    m_personal = fx.matter(alice.personal_id, alice, "Personal matter")

    fx.assign(firm_a, m_alice, bob, "drafter")
    fx.assign(firm_a, m_alice, carol, "drafter")
    fx.assign(firm_a, m_wall, dave, "co_counsel")
    fx.assign(firm_a, m_secret, bob, "researcher")
    fx.assign(firm_a, m_gina, team, "reviewer")
    fx.wall(firm_a, matter=m_wall, members=[dave])

    art_bob = fx.artifact(firm_a, bob, matter=m_alice)
    art_alice = fx.artifact(firm_a, alice, matter=m_alice)
    art_conf = fx.artifact(firm_a, alice, matter=m_alice, classification="confidential")
    art_final = fx.artifact(firm_a, alice, matter=m_alice, workflow_state="finalized")
    art_gina = fx.artifact(firm_a, gina, matter=m_gina)
    art_wall = fx.artifact(firm_a, alice, matter=m_wall)
    art_b = fx.artifact(firm_b, erin, matter=m_b)
    art_matterless_bob = fx.artifact(firm_a, bob)
    art_personal = fx.artifact(alice.personal_id, alice, matter=m_personal)
    doc_plain = fx.document(firm_a, alice, matter=m_alice)
    doc_evidence = fx.document(firm_a, alice, matter=m_alice, feature="evidence")
    doc_strategy = fx.document(firm_a, alice, matter=m_alice, feature="strategy")
    doc_gina = fx.document(firm_a, gina, matter=m_gina)
    doc_deleted = fx.document(firm_a, alice, matter=m_alice, deleted=True)
    sess_bob = fx.session(firm_a, bob)                      # matterless: private to bob
    sess_matter = fx.session(firm_a, bob, matter=m_alice)
    ev_firm = fx.event(firm_a, gina)                        # the shared firm calendar
    ev_matter = fx.event(firm_a, alice, matter=m_alice)

    P = fx.principal
    pa, pb, pc, pd = P(alice, firm_a), P(bob, firm_a), P(carol, firm_a), P(dave, firm_a)
    pe_b, pf, pg, ph, pi = P(erin, firm_b), P(frank, firm_a), P(gina, firm_a), P(hank, firm_a), P(ivy, firm_a)

    # ------------------------------------------------------------ identities
    s.section("identity")
    s.check("anonymous is denied", reason(ANONYMOUS, "artifact.view", art_bob) == "AUTHENTICATION_REQUIRED")
    s.check("a service principal never reaches tenant content",
            reason(service_principal("healing"), "artifact.view", art_bob) == "SERVICE_SCOPE")
    with db_cursor(commit=True) as cur:
        cur.execute("UPDATE app_users SET status = 'disabled' WHERE id = %s", [bob.id])
    s.check("a disabled account is denied", reason(P(bob, firm_a), "artifact.view", art_bob) == "IDENTITY_INACTIVE")
    with db_cursor(commit=True) as cur:
        cur.execute("UPDATE app_users SET status = 'active' WHERE id = %s", [bob.id])
    s.check("a missing resource is denied", reason(pa, "artifact.view", None) == "RESOURCE_NOT_FOUND")
    s.check("a deleted document resolves to nothing", res.document(doc_deleted.uid) is None)
    s.check("a deleted document is not found even when resolved",
            reason(pa, "document.view", doc_deleted) == "RESOURCE_NOT_FOUND")

    # -------------------------------------------------------------- contexts
    s.section("contexts")
    s.check("the Personal owner may do anything in Personal", all(
        allowed(P(alice), f"artifact.{v}", art_personal) for v in ("view", "edit", "delete", "share", "export")))
    s.check("Personal owner is the only one: another user's principal there is denied",
            reason(P(bob, alice.personal_id), "artifact.view", art_personal) == "CONTEXT_MISMATCH")
    s.check("a Personal resource is invisible from the owner's firm context",
            reason(pa, "artifact.view", art_personal) == "CONTEXT_MISMATCH")
    s.check("a firm resource is invisible from the owner's Personal context",
            reason(P(alice), "artifact.view", art_alice) == "CONTEXT_MISMATCH")
    s.check("membership in Firm B grants nothing in Firm A",
            reason(pe_b, "artifact.view", art_alice) == "CONTEXT_MISMATCH")
    s.check("a Firm B member forced into Firm A has no membership",
            reason(P(erin, firm_a), "artifact.view", art_alice) == "MEMBERSHIP_REQUIRED")
    s.check("resolve_context ignores a hint for a firm the user is not in",
            resolve_context(erin.id, hint_uid=firm_a.uid, session_org_id=None) == erin.personal_id)
    s.check("resolve_context ignores a hint for someone else's Personal context",
            resolve_context(bob.id, hint_uid=alice.personal_uid, session_org_id=None) == bob.personal_id)
    s.check("resolve_context honours a valid firm hint",
            resolve_context(bob.id, hint_uid=firm_a.uid, session_org_id=None) == firm_a.id)
    s.check("resolve_context drops a session org the user was suspended from",
            resolve_context(frank.id, hint_uid=None, session_org_id=firm_a.id) == frank.personal_id)
    s.check("the platform context is never usable", not context_is_usable(
        fetch_one("SELECT id, org_type, status, owner_user_id FROM organizations WHERE org_type = 'platform'"),
        alice.id))

    # ------------------------------------------------------------ membership
    s.section("membership")
    s.check("a suspended member is denied even on an assigned matter",
            reason(pf, "matter.view", m_alice) == "MEMBERSHIP_INACTIVE")
    s.check("a member past their end date is denied", reason(pi, "matter.view", m_alice) == "MEMBERSHIP_INACTIVE")
    fx.grant(firm_a, ivy, resource=art_alice, verbs=["view"])
    s.check("an explicit grant does not revive an ended membership",
            reason(P(ivy, firm_a), "artifact.view", art_alice) == "MEMBERSHIP_INACTIVE")
    fx.set_member(firm_a, hank, seat_status="inactive")
    s.check("an inactive seat is denied", reason(P(hank, firm_a), "matter.view", m_gina) == "SEAT_INACTIVE")
    fx.set_member(firm_a, hank, seat_status="active")
    fx.set_member(firm_a, frank, starts_at=_now() + timedelta(days=2), status="active")
    s.check("a membership that has not started yet is denied",
            reason(P(frank, firm_a), "matter.view", m_alice) == "MEMBERSHIP_INACTIVE")
    fx.set_member(firm_a, frank, starts_at=None, status="suspended")

    # ----------------------------------------------------------- ownership
    s.section("ownership is not access")
    s.check("the firm owner works on the matter they created (responsible)", allowed(pa, "matter.view", m_alice))
    s.check("the firm owner cannot open a matter they are not assigned to",
            reason(pa, "matter.view", m_gina) == "MATTER_ACCESS_REQUIRED")
    s.check("…nor its drafts", not allowed(pa, "artifact.view", art_gina))
    s.check("an admin's capabilities grant no content",
            engine.authorize_capability(pg, "member.manage").allowed and not allowed(pg, "matter.view", m_alice))
    s.check("an admin works on the matter they created", allowed(pg, "artifact.edit", art_gina))

    # ----------------------------------------------------------- assignment
    s.section("assignment and profile")
    s.check("unassigned junior lawyer is denied", not allowed(pb, "matter.view", m_gina))
    s.check("assigned junior lawyer views the matter", allowed(pb, "matter.view", m_alice))
    s.check("…edits a draft", allowed(pb, "artifact.edit", art_alice))
    s.check("…cannot approve (verbs are not monotonic)", reason(pb, "artifact.approve", art_bob) == "ACTION_NOT_PERMITTED")
    s.check("…cannot export", not allowed(pb, "artifact.export", art_alice))
    s.check("…views evidence but cannot edit it",
            allowed(pb, "document.view", doc_evidence) and not allowed(pb, "document.edit", doc_evidence))
    s.check("…cannot see strategy", not allowed(pb, "document.view", doc_strategy))
    s.check("…sees a confidential draft (clearance confidential)", allowed(pb, "artifact.view", art_conf))
    s.check("…is kept out of a highly restricted matter despite assignment",
            reason(pb, "matter.view", m_secret) == "CONFIDENTIALITY_RESTRICTED")
    s.check("the intern edits drafts but cannot see documents",
            allowed(pc, "artifact.edit", art_alice) and not allowed(pc, "document.view", doc_plain))
    s.check("the intern's clearance keeps a confidential draft out",
            reason(pc, "artifact.view", art_conf) == "CONFIDENTIALITY_RESTRICTED")
    s.check("a team assignment reaches its members", allowed(ph, "artifact.view", art_gina))
    s.check("…with the member's own profile verbs (reviewer approves, never edits)",
            allowed(ph, "artifact.approve", art_gina) and not allowed(ph, "artifact.edit", art_gina))
    s.check("a matter event follows the matter", allowed(pb, "event.view", ev_matter)
            and not allowed(pg, "event.view", ev_matter) and not allowed(pc, "event.view", ev_matter))
    s.check("the firm calendar's matterless event is shared", allowed(pb, "event.view", ev_firm))

    scoped = fx.assign(firm_a, m_gina, carol, "drafter", features=["drafting"])
    pc = P(carol, firm_a)
    s.check("a feature-scoped assignment covers its feature",
            allowed(pc, "artifact.edit", art_gina) and allowed(pc, "matter.view", m_gina))
    s.check("…and nothing else", not allowed(pc, "document.view", doc_gina))
    kim = fx.user("Kim")
    fx.member(firm_a, kim, "junior_lawyer")
    fx.assign(firm_a, m_gina, kim, "drafter", ends_at=_now() - timedelta(minutes=1))
    s.check("an expired assignment grants nothing", not allowed(P(kim, firm_a), "matter.view", m_gina))
    lee = fx.user("Lee")
    fx.member(firm_a, lee, "junior_lawyer")
    fx.assign(firm_a, m_gina, lee, "drafter", starts_at=_now() + timedelta(days=1))
    s.check("a future assignment grants nothing yet", not allowed(P(lee, firm_a), "matter.view", m_gina))

    # ------------------------------------------------------- grants / denies
    s.section("grants and denies")
    fx.grant(firm_a, bob, effect="deny", verbs=["view"], resource=art_alice)
    pb = P(bob, firm_a)
    s.check("an explicit deny beats an assignment", reason(pb, "artifact.view", art_alice) == "EXPLICIT_DENY")
    s.check("…only for its own verbs", allowed(pb, "artifact.edit", art_alice))
    fx.grant(firm_a, bob, verbs=["view"], resource=art_alice)
    s.check("an allow cannot outvote a deny on the same resource",
            reason(P(bob, firm_a), "artifact.view", art_alice) == "EXPLICIT_DENY")
    fx.grant(firm_a, carol, verbs=["view"], resource=doc_gina)
    pc = P(carol, firm_a)
    s.check("a resource grant opens exactly that resource", allowed(pc, "document.view", doc_gina))
    s.check("…with exactly its verbs", not allowed(pc, "document.download", doc_gina))
    fx.grant(firm_a, carol, verbs=["view"], resource=art_conf)
    s.check("a grant without clearance does not lift classification",
            reason(P(carol, firm_a), "artifact.view", art_conf) == "CONFIDENTIALITY_RESTRICTED")
    fx.grant(firm_a, carol, verbs=["view"], resource=art_conf, clearance="confidential")
    s.check("a grant with clearance does", allowed(P(carol, firm_a), "artifact.view", art_conf))
    fx.grant(firm_a, gina, verbs=["view"], resource=doc_plain, expires_at=_now() - timedelta(seconds=5))
    s.check("an expired grant grants nothing", not allowed(P(gina, firm_a), "document.view", doc_plain))
    fx.grant(firm_a, {"type": "role", "id": firm_a.roles["admin"]}, verbs=["view"], scope_type="matter",
             matter=m_alice)
    s.check("a role grant reaches every holder of the role", allowed(P(gina, firm_a), "matter.view", m_alice))
    fx.grant(firm_a, gina, effect="deny", verbs=["*"], scope_type="organization")
    s.check("an organization-wide deny beats everything", not allowed(P(gina, firm_a), "artifact.view", art_gina))

    # ------------------------------------------------------------------ walls
    s.section("ethical walls")
    s.check("a walled partner is denied despite assignment", reason(pd, "matter.view", m_wall) == "ETHICAL_WALL")
    s.check("…and denied every resource in it", reason(pd, "artifact.view", art_wall) == "ETHICAL_WALL")
    fx.grant(firm_a, dave, verbs=["view"], resource=art_wall)
    s.check("a grant cannot cross a wall", reason(P(dave, firm_a), "artifact.view", art_wall) == "ETHICAL_WALL")
    fx.assign(firm_a, m_wall, team, "reviewer")
    fx.wall(firm_a, matter=m_wall, members=[team])
    s.check("a team wall keeps its members out", reason(P(hank, firm_a), "matter.view", m_wall) == "ETHICAL_WALL")
    fx.wall(firm_a, resource=art_alice, members=[carol])
    s.check("a resource wall keeps a person out of one resource",
            reason(P(carol, firm_a), "artifact.view", art_alice) == "ETHICAL_WALL"
            and allowed(P(carol, firm_a), "artifact.view", art_bob))

    # ------------------------------------------------------- state / policy
    s.section("state and policy")
    s.check("a finalized draft is readable", allowed(pa, "artifact.view", art_final))
    s.check("a finalized draft is frozen", reason(pa, "artifact.edit", art_final) == "RESOURCE_STATE")
    s.check("no self-approval by default", reason(pa, "artifact.approve", art_alice) == "POLICY_DENIED")
    s.check("approving someone else's draft is allowed", allowed(pa, "artifact.approve", art_bob))
    fx.policy(firm_a, export_enabled=False)
    s.check("export disabled by policy beats the owner's profile",
            reason(P(alice, firm_a), "artifact.export", art_alice) == "POLICY_DENIED")
    s.check("…and the export capability", not engine.authorize_capability(P(alice, firm_a), "export.create").allowed)
    fx.policy(firm_a, export_enabled=True, self_approval_allowed=True)
    s.check("policy changes apply on the next principal", allowed(P(alice, firm_a), "artifact.approve", art_alice))

    # -------------------------------------------------------- capabilities
    s.section("capabilities")
    s.check("a junior lawyer cannot manage members",
            engine.authorize_capability(pb, "member.manage").reason == "ADMIN_PERMISSION_REQUIRED")
    s.check("an owner can", engine.authorize_capability(pa, "member.manage").allowed)
    s.check("a Personal owner has no member administration",
            engine.authorize_capability(P(alice), "member.manage").reason == "PERSONAL_CONTEXT")
    s.check("a Personal owner may export and review access in Personal",
            engine.authorize_capability(P(alice), "export.create").allowed)
    s.check("a suspended member has no capabilities",
            not engine.authorize_capability(pf, "member.view").allowed)
    s.check("platform capabilities need platform staff",
            engine.authorize_capability(pa, "platform.corpus.review").reason == "PLATFORM_STAFF_REQUIRED")
    fx.platform_staff(bob, "staff")
    s.check("platform staff reviews the corpus", engine.authorize_capability(P(bob), "platform.corpus.review").allowed)
    s.check("platform staff (not admin) cannot change platform settings",
            not engine.authorize_capability(P(bob), "platform.settings.manage").allowed)
    s.check("platform staff gets no tenant content from being staff",
            not allowed(P(bob, firm_a), "artifact.view", art_gina))
    s.check("an unknown action is refused loudly", s.raises(engine.authorize, pa, "artifact.teleport", art_bob) is not None)

    # ----------------------------------------------------- private resources
    s.section("private resources")
    s.check("a matterless research session is its author's alone",
            allowed(P(bob, firm_a), "session.view", sess_bob) and
            reason(pa, "session.view", sess_bob) == "RESOURCE_ACCESS_DENIED")
    s.check("a matter research session follows the matter", allowed(pa, "session.view", sess_matter))
    s.check("a matterless draft is visible to its creator", allowed(P(bob, firm_a), "artifact.view", art_matterless_bob))
    s.check("…and not to an assigned-scope colleague", not allowed(pa, "artifact.view", art_matterless_bob))

    # --------------------------------------------------------- invalidation
    s.section("revocation takes effect on the next request")
    before = allowed(P(bob, firm_a), "matter.view", m_alice)
    with db_cursor(commit=True) as cur:
        cur.execute("UPDATE matter_assignments SET status = 'completed' WHERE matter_id = %s AND subject_id = %s "
                    "AND subject_type = 'user'", [m_alice.id, bob.id])
        bump_versions(cur, f"org:{firm_a.id}")
    s.check("removing an assignment removes access immediately",
            before and not allowed(P(bob, firm_a), "matter.view", m_alice))
    fx.assign(firm_a, m_alice, bob, "drafter")

    # ------------------------------------------------------ list == decide
    s.section("list scoping agrees with per-resource decisions")
    pool = {
        "artifact": [r["id"] for r in fetch_all("SELECT id FROM workspace_artifacts WHERE organization_id = ANY(%s)",
                                                [[firm_a.id, firm_b.id, alice.personal_id]])],
        "document": [r["id"] for r in fetch_all("SELECT id FROM workspace_documents WHERE organization_id = ANY(%s) "
                                                "AND is_deleted = false", [[firm_a.id, firm_b.id, alice.personal_id]])],
        "session": [r["id"] for r in fetch_all("SELECT id FROM workspace_sessions WHERE organization_id = ANY(%s)",
                                               [[firm_a.id, firm_b.id]])],
    }
    tables = {"artifact": "workspace_artifacts", "document": "workspace_documents", "session": "workspace_sessions"}

    def listed(p, rtype, verb="view") -> set[int]:
        where, params = engine.scope_sql(p, rtype, verb, "x")
        return {int(r["id"]) for r in fetch_all(
            f"SELECT x.id FROM {tables[rtype]} x WHERE x.id = ANY(%s) AND {where}", [pool[rtype], *params])}

    def decided(p, rtype, verb="view") -> set[int]:
        return {i for i in pool[rtype] if allowed(p, f"{rtype}.{verb}", res.by_type_id(rtype, i))}

    people = {"alice": alice, "bob": bob, "carol": carol, "dave": dave, "gina": gina, "hank": hank, "erin": erin}
    mismatches = []
    for name, u in people.items():
        for ctx in (firm_a, firm_b, None):
            p = P(u, ctx) if ctx is None or fetch_one(
                "SELECT 1 AS x FROM organization_members WHERE organization_id = %s AND user_id = %s",
                [ctx.id, u.id]) else None
            if p is None:
                continue
            for rtype in pool:
                for verb in ("view", "edit"):
                    a, b = listed(p, rtype, verb), decided(p, rtype, verb)
                    if a != b:
                        mismatches.append((name, ctx.name if ctx else "personal", rtype, verb,
                                           sorted(a - b), sorted(b - a)))
    s.check("scope_sql == authorize for every person, context, type and verb", not mismatches, mismatches[:5])

    # ---------------------------------------------------- property / invariants
    s.section("randomized invariants")
    rng = random.Random(20240917)
    subjects = [bob, carol, dave, hank]
    arts = [fx.artifact(firm_a, alice, matter=rng.choice([m_alice, m_gina, m_wall]),
                        classification=rng.choice(registry.CLASSIFICATIONS[:3])) for _ in range(12)]
    denies: set[tuple[int, int]] = set()
    walls: set[tuple[int, int]] = set()
    for _ in range(30):
        u = rng.choice(subjects)
        a = rng.choice(arts)
        kind = rng.random()
        if kind < 0.35:
            fx.grant(firm_a, u, effect="deny", verbs=["view"], resource=a)
            denies.add((u.id, a.id))
        elif kind < 0.5:
            fx.wall(firm_a, resource=a, members=[u])
            walls.add((u.id, a.id))
        else:
            fx.grant(firm_a, u, verbs=rng.choice([["view"], ["view", "edit"], ["edit"]]), resource=a,
                     clearance=rng.choice([None, "confidential"]))
    clear_cache()
    violations = []
    for u in subjects + [erin]:
        p = P(u, firm_a) if u is not erin else P(erin, firm_b)
        for a in arts:
            d = engine.authorize(p, "artifact.view", a)
            if d.allowed and (u.id, a.id) in denies:
                violations.append(("deny ignored", u.name, a.uid))
            if d.allowed and (u.id, a.id) in walls:
                violations.append(("wall ignored", u.name, a.uid))
            if d.allowed and p.context.id != a.org_id:
                violations.append(("context crossed", u.name, a.uid))
            if d.allowed and not registry.at_most(a.classification, "confidential"):
                violations.append(("classification ignored", u.name, a.uid))
            if d.allowed and d.source is None:
                violations.append(("allow without a source", u.name, a.uid))
            if not d.allowed and d.reason == "ALLOW":
                violations.append(("inconsistent decision", u.name, a.uid))
    s.check("no allow ever crosses a deny, a wall, a context or clearance", not violations, violations[:5])
    decisions = [engine.authorize(P(bob, firm_a), "artifact.view", a).allowed for a in arts]
    s.check("decisions are deterministic", decisions == [engine.authorize(P(bob, firm_a), "artifact.view", a).allowed
                                                         for a in arts])
    pool["artifact"] = [a.id for a in arts] + pool["artifact"]
    mismatches = [(u.name, sorted(listed(P(u, firm_a), "artifact") ^ decided(P(u, firm_a), "artifact")))
                  for u in subjects if listed(P(u, firm_a), "artifact") != decided(P(u, firm_a), "artifact")]
    s.check("list scoping still agrees after random grants, denies and walls", not mismatches, mismatches[:3])

    s.section("visible matters")
    vm = engine.visible_matter_ids(P(bob, firm_a))
    s.check("visible matters = assigned, cleared, unwalled", set(vm) == {m_alice.id})
    s.check("the Personal owner sees every Personal matter (None = all)", engine.visible_matter_ids(P(alice)) is None)
    s.check("a Firm B user sees no Firm A matter", not set(engine.visible_matter_ids(pe_b) or []) & {
        m_alice.id, m_gina.id, m_secret.id, m_wall.id})
except Exception as exc:  # noqa: BLE001
    import traceback

    traceback.print_exc()
    s.check("suite ran to completion", False, f"{type(exc).__name__}: {exc}")

s.finish(fx)
