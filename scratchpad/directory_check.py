"""The staff directory acts through the engine, not beside it.

    Backend/.venv/Scripts/python.exe Backend/scratchpad/directory_check.py

A Command Center that *records* a suspension is worthless. What is proved here
is that each action changes something the authorization engine already reads, so
the next request is refused by the same code that refuses everything else:

* suspending an account writes the status column `_principal_block` already
  checks, and the engine then answers `IDENTITY_INACTIVE`;
* restricting a membership writes the status `_principal_block` already checks,
  and the engine answers `MEMBERSHIP_INACTIVE` — measured here before and after,
  on a real firm;
* releasing it puts the access back, and the seat was never taken away;
* revoking sessions ends them.

And that the gates cannot be skipped:

* no module in `directory/` opens a transaction of its own, so every write goes
  through `governance/sensitive.py`, which applies whatever the registry says
  that capability needs;
* with the approvals table absent, an action needing two people is **refused**
  rather than quietly becoming a one-person action;
* an action needing step-up is refused without a credential;
* a staff member cannot change anybody's sign-in address, correct a closed
  account into an active one, take the last owner's role away, or transfer a
  Personal workspace.

Self-cleaning. It writes real accounts and a real firm in the fixture's own
domain and purges them.
"""
from __future__ import annotations

import os
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
os.environ.setdefault("ORCHESTRATION_WORKERS_ENABLED", "false")
os.environ.setdefault("HEALING_WORKER_ENABLED", "false")

from authz_fixture import PASSWORD, Fixture, Suite  # noqa: E402

from Backend.authz import engine, registry as R, seats  # noqa: E402
from Backend.authz.guard import AccessDenied  # noqa: E402
from Backend.db import execute, fetch_all, fetch_one, init_pool  # noqa: E402
from Backend.directory import DirectoryError, orgs, people  # noqa: E402
from Backend.governance.approvals import ApprovalError, ApprovalRequired  # noqa: E402
from Backend.notifications.security import KINDS  # noqa: E402
from Backend.security.stepup import StepUpRequired  # noqa: E402

BACKEND = Path(__file__).resolve().parents[1]


def staff_principal(fx: Fixture, user, *capabilities: str):
    """A platform admin holding exactly the named capabilities.

    The grant cache is seeded directly, as `platform_governance_check` does, so
    the engine's decision is measured without needing the governance schema —
    which is the deployment state this suite runs in.
    """
    p = fx.principal(user, user.personal_id)
    object.__setattr__(p, "_grants", frozenset((c, None) for c in capabilities))
    return p


def main() -> None:  # noqa: C901 - one suite, read top to bottom
    s = Suite("directory")
    fx = Fixture()
    init_pool()

    try:
        # -------------------------------------------------------------------
        s.section("static: no write escapes the one door")
        # -------------------------------------------------------------------
        sources = {name: (BACKEND / "directory" / f"{name}.py").read_text(encoding="utf-8")
                   for name in ("people", "orgs", "router")}
        for name in ("people", "orgs"):
            s.check(f"{name}.py opens no transaction of its own",
                    "db_cursor" not in sources[name])
        writers = []
        for name in ("people", "orgs"):
            for match in re.finditer(r"^def ([a-z_]+)\(actor", sources[name], re.MULTILINE):
                body = sources[name][match.start():]
                body = body[:body.find("\ndef ", 1) if body.find("\ndef ", 1) > 0 else len(body)]
                if "sensitive.perform(" not in body:
                    writers.append(f"{name}.{match.group(1)}")
        s.check("every action that takes an actor goes through sensitive.perform",
                not writers, str(writers))
        gate = (BACKEND / "governance" / "sensitive.py").read_text(encoding="utf-8")
        s.check("the capability is checked before anything else",
                gate.index("require_capability(") < gate.index("approvals.guard("))
        s.check("the approval is raised before a credential is collected, so no proof is spent "
                "on an action that cannot run yet",
                gate.index("approvals.guard(") < gate.index("stepup.require("))
        s.check("step-up is spent in the work's own transaction",
                "stepup.require(actor, capability, password=password, totp=totp, cur=cur)" in gate)
        s.check("so is the approval",
                "approvals.consume(cur, approval[\"uid\"], actor, action, payload)" in gate)
        # The precise table names, as `authz_leakage_check` spells them. A
        # looser pattern matched the notification kind `workspace_restricted`,
        # which is a word rather than a table — and a check that fails on prose
        # is a check nobody will keep.
        TENANT = re.compile(r"\bworkspace_(documents|document_chunks|artifacts|sessions|messages|"
                            r"matters|events|practice_items)\b")
        s.check("the directory reads no workspace table and imports no matter module",
                not TENANT.search(sources["people"] + sources["orgs"])
                and "Backend.casespace" not in sources["people"] + sources["orgs"])
        s.check("a sign-in address is not something staff can correct",
                people.CORRECTABLE == ("full_name", "phone")
                and not re.search(r"^\s+email\s*:", sources["router"].split(
                    "class ProfileCorrection")[1].split("@router")[0], re.MULTILINE))
        s.check("every action states a reason, with a floor",
                "REASON = Field(min_length=20" in sources["router"])

        s.section("the registry says which gates each action needs")
        s.check("suspending an account needs step-up and a second person",
                "platform.users.suspend" in R.PLATFORM_STEP_UP
                and "platform.users.suspend" in R.PLATFORM_NEEDS_APPROVAL)
        s.check("restricting one membership needs step-up and not a second person, so the narrower "
                "action stays the cheaper one",
                "platform.users.restrict" in R.PLATFORM_STEP_UP
                and "platform.users.restrict" not in R.PLATFORM_NEEDS_APPROVAL)
        s.check("an organization's lifecycle is its own capability, not bundled into 'update'",
                "platform.orgs.lifecycle" in R.PLATFORM_CAPABILITIES
                and "platform.orgs.lifecycle" in R.PLATFORM_STEP_UP
                and "platform.orgs.lifecycle" in R.PLATFORM_NEEDS_APPROVAL)
        s.check("…and it needs the admin role and an explicit grant",
                "platform.orgs.lifecycle" in R.PLATFORM_ADMIN_CAPABILITIES
                and "platform.orgs.lifecycle" in R.PLATFORM_GRANTED_CAPABILITIES)
        s.check("giving access back is a different capability from taking it away",
                "platform.users.reactivate" in R.PLATFORM_CAPABILITIES
                and "platform.users.reactivate" not in R.PLATFORM_STEP_UP)
        for kind in ("account_suspended", "account_reactivated", "sessions_revoked",
                     "ownership_transferred"):
            s.check(f"the person is told: '{kind}' is a notification the customer receives",
                    kind in KINDS and KINDS[kind][0] == "security")

        # -------------------------------------------------------------------
        s.section("setup: a firm, its owner, and somebody to act on")
        # -------------------------------------------------------------------
        boss = fx.user("Boss")
        victim = fx.user("Victim")
        other = fx.user("Other")
        staff = fx.user("Staffer")
        fx.platform_staff(staff, "admin")
        firm = fx.firm("Directory Firm", owner=boss)
        fx.member(firm, victim, "junior_lawyer")
        fx.member(firm, other, "admin")
        fx.entitle(firm, "legacy")
        s.check("the firm has an owner and two other members",
                len(orgs.detail(firm.uid)["members"]) == 3)

        read = staff_principal(fx, staff, "platform.users.read", "platform.orgs.read")

        s.section("a customer account holds none of this")
        customer = fx.principal(boss, firm.id)
        s.check("an organization's own owner cannot read the staff directory",
                not engine.authorize_capability(customer, "platform.users.read").allowed)
        s.check("…and the refusal is about staff, not about their role",
                engine.authorize_capability(customer, "platform.users.read").reason
                == "PLATFORM_STAFF_REQUIRED")
        s.check("a staff account without the grant cannot either",
                not engine.authorize_capability(
                    staff_principal(fx, staff), "platform.users.read").allowed)

        # -------------------------------------------------------------------
        s.section("reading: accounts and workspaces, and nothing they contain")
        # -------------------------------------------------------------------
        found = people.search(query=victim.email)
        s.check("the directory finds an account by address",
                [r["uid"] for r in found["results"]] == [victim.uid], str(found["results"]))
        s.check("a page says whether there is another", found["has_more"] is False)
        s.check("the internal id is not handed out, only the uid",
                all("id" not in row for row in found["results"]))
        one = people.detail(victim.uid)
        # Both of them: the firm, and the person's own Personal workspace. The
        # Personal one is shown because a reader should see that it exists and
        # that it is theirs; it carries `org_type: individual`, and the actions
        # refuse to treat it as a workspace with an administrator.
        s.check("an account shows every workspace it belongs to",
                {m["organization_uid"] for m in one["memberships"]} == {firm.uid, victim.personal_uid},
                str([m["organization_uid"] for m in one["memberships"]]))
        in_firm = next(m for m in one["memberships"] if m["organization_uid"] == firm.uid)
        s.check("…with the role and the seat state",
                in_firm["role_key"] == "junior_lawyer" and in_firm["seat_status"] == "active")
        s.check("…and the Personal one is marked as what it is",
                next(m for m in one["memberships"]
                     if m["organization_uid"] == victim.personal_uid)["org_type"] == "individual")
        CONTENT = ("matters", "documents", "drafts", "matter_count", "document_count")
        s.check("…and no count of anything in the workspace",
                not [k for k in CONTENT if k in one],
                str([k for k in CONTENT if k in one]))
        workspace = orgs.detail(firm.uid)
        s.check("a workspace shows its seats", workspace["seats"]["used"] == 3)
        s.check("…its plan", (workspace["entitlement"] or {}).get("plan_code") == "legacy")
        s.check("…and no count of its matters, documents or drafts",
                not [k for k in CONTENT if k in workspace],
                str([k for k in CONTENT if k in workspace]))
        s.check("the platform's own context is not listed among the customers",
                not [r for r in orgs.search(limit=200)["results"] if r["org_type"] == "platform"])
        s.check("a workspace says which lifecycle states it can move to",
                "suspended" in workspace["lifecycle_options"])

        # -------------------------------------------------------------------
        s.section("an action needing two people is refused, not downgraded")
        # -------------------------------------------------------------------
        # `platform_governance.sql` is not applied on this deployment, so there
        # is nowhere to record an approval. That must make the action
        # impossible, never single-handed.
        suspender = staff_principal(fx, staff, "platform.users.suspend")
        err = Suite.raises(people.suspend, suspender, victim.uid,
                           reason="Reported to us as compromised by the firm's own owner.",
                           password=PASSWORD)
        s.check("suspending an account is refused while approvals are not configured",
                isinstance(err, (ApprovalError, ApprovalRequired)),
                f"{type(err).__name__}: {err}")
        s.check("…with a 501, saying it is not set up rather than denying the permission",
                isinstance(err, ApprovalError) and err.status == 501, getattr(err, "status", None))
        s.check("…and the account is untouched",
                fetch_one("SELECT status FROM app_users WHERE id = %s", [victim.id])["status"]
                == "active")
        mover = staff_principal(fx, staff, "platform.orgs.lifecycle")
        err = Suite.raises(orgs.set_lifecycle, mover, firm.uid, target="suspended",
                           reason="The firm asked us to pause the workspace while they decide.",
                           password=PASSWORD)
        s.check("so is suspending a workspace", isinstance(err, ApprovalError) and err.status == 501)
        s.check("…and its lifecycle is untouched",
                fetch_one("SELECT lifecycle_state FROM organizations WHERE id = %s",
                          [firm.id])["lifecycle_state"] == "active")

        s.section("an action needing step-up is refused without a credential")
        revoker = staff_principal(fx, staff, "platform.users.revoke_sessions")
        err = Suite.raises(people.revoke_sessions, revoker, victim.uid,
                           reason="The firm reported a lost laptop this morning.")
        s.check("revoking sessions without a password is refused",
                isinstance(err, StepUpRequired), f"{type(err).__name__}: {err}")
        s.check("…with the code a screen turns into a password prompt",
                getattr(err, "code", None) == "step_up_required")

        s.section("…and goes through with one")
        fx.login(victim, firm)
        fx.login(victim, firm)
        live = fetch_one("SELECT count(*) AS n FROM auth_sessions WHERE user_id = %s "
                         "AND revoked_at IS NULL", [victim.id])["n"]
        s.check("the account has live sessions", int(live) >= 2, str(live))
        done = people.revoke_sessions(revoker, victim.uid,
                                      reason="The firm reported a lost laptop this morning.",
                                      password=PASSWORD)
        s.check("every session is ended", int(done["sessions_revoked"]) >= 2, str(done))
        s.check("…and none is left live",
                int(fetch_one("SELECT count(*) AS n FROM auth_sessions WHERE user_id = %s "
                              "AND revoked_at IS NULL", [victim.id])["n"]) == 0)
        s.check("the person is told",
                bool(fetch_one(
                    "SELECT 1 AS found FROM notifications WHERE user_id = %s AND title = %s",
                    [victim.id, KINDS["sessions_revoked"][1]])))
        s.check("a wrong password is refused",
                isinstance(Suite.raises(people.revoke_sessions, revoker, victim.uid,
                                        reason="Checking that the wrong password is refused here.",
                                        password="not-the-password"), StepUpRequired))

        # -------------------------------------------------------------------
        s.section("restricting one membership: the engine refuses the next request")
        # -------------------------------------------------------------------
        before = engine.principal_state(fx.principal(victim, firm))
        s.check("the member can work in the firm", before.allowed, before.reason)
        restrictor = staff_principal(fx, staff, "platform.users.restrict")
        seats_before = seats.summary(firm.id)
        result = people.restrict(restrictor, victim.uid, firm.uid,
                                 reason="The firm asked us to pause this person while they "
                                        "investigate an internal matter.",
                                 password=PASSWORD)
        s.check("the membership is suspended", result["status"] == "suspended")
        after = engine.principal_state(fx.principal(victim, firm))
        s.check("and the engine now refuses them, with no change to the engine",
                not after.allowed and after.reason == "MEMBERSHIP_INACTIVE", after.reason)
        s.check("their own Personal workspace still works",
                engine.principal_state(fx.principal(victim, victim.personal_id)).allowed)
        s.check("the account itself is untouched",
                fetch_one("SELECT status FROM app_users WHERE id = %s", [victim.id])["status"]
                == "active")
        s.check("the seat is kept, so the firm cannot fill it and leave them locked out",
                seats.summary(firm.id)["used"] == seats_before["used"]
                and result["seat_kept"] is True)
        s.check("the firm's owners are told that permissions changed",
                bool(fetch_one("SELECT 1 AS found FROM notifications WHERE organization_id = %s "
                               "AND user_id = %s AND title = %s",
                               [firm.id, boss.id, KINDS["permission_changed"][1]])))
        s.check("it is recorded in the firm's own audit chain, where the firm can see it",
                bool(fetch_one("SELECT 1 AS found FROM audit_events WHERE organization_id = %s "
                               "AND event_type = 'PLATFORM_MEMBERSHIP_RESTRICTED'", [firm.id])))
        s.check("and it shows on the account as a staff action",
                "PLATFORM_MEMBERSHIP_RESTRICTED"
                in [row["event_type"] for row in people.staff_actions(victim.uid)])
        s.check("restricting it twice is refused rather than written twice",
                isinstance(Suite.raises(people.restrict, restrictor, victim.uid, firm.uid,
                                        reason="Checking that a second restriction is refused.",
                                        password=PASSWORD), DirectoryError))

        s.section("…and releasing it puts the access back")
        releaser = staff_principal(fx, staff, "platform.users.reactivate")
        people.release(releaser, victim.uid, firm.uid,
                       reason="The firm has finished looking into it and asked us to restore access.")
        back = engine.principal_state(fx.principal(victim, firm))
        s.check("the member can work again", back.allowed, back.reason)
        s.check("releasing something that is not restricted is refused",
                isinstance(Suite.raises(people.release, releaser, victim.uid, firm.uid,
                                        reason="Checking that this is refused when not suspended."),
                           DirectoryError))

        # -------------------------------------------------------------------
        s.section("the account status column is the one the engine reads")
        # -------------------------------------------------------------------
        # Suspension itself cannot run here (no approvals table), so the column
        # the service writes is set directly and the engine is asked. If this
        # ever stopped being the column `_principal_block` checks, the service
        # would be writing a word nothing reads.
        execute("UPDATE app_users SET status = 'suspended' WHERE id = %s", [victim.id])
        from Backend.authz.principal import bump_versions
        from Backend.db import db_cursor

        with db_cursor(commit=True) as cur:
            bump_versions(cur, f"user:{victim.id}")
        blocked = engine.principal_state(fx.principal(victim, firm))
        s.check("a suspended account is refused everywhere, by the engine",
                not blocked.allowed and blocked.reason == "IDENTITY_INACTIVE", blocked.reason)
        s.check("…including its own Personal workspace",
                not engine.principal_state(fx.principal(victim, victim.personal_id)).allowed)

        s.section("reactivation is a compare-and-set, and only from suspended")
        reactivator = staff_principal(fx, staff, "platform.users.reactivate")
        people.reactivate(reactivator, victim.uid,
                          reason="The firm confirmed the report was mistaken, so access is restored.")
        s.check("the account works again",
                engine.principal_state(fx.principal(victim, firm)).allowed)
        s.check("reactivating an active account is refused",
                isinstance(Suite.raises(people.reactivate, reactivator, victim.uid,
                                        reason="Checking that an active account is refused here."),
                           DirectoryError))
        execute("UPDATE app_users SET status = 'deleted' WHERE id = %s", [victim.id])
        err = Suite.raises(people.reactivate, reactivator, victim.uid,
                           reason="Checking that a closed account cannot be revived from here.")
        s.check("a closed account cannot be revived through the Command Center",
                isinstance(err, DirectoryError) and err.status == 409, str(err))
        s.check("…and the refusal says where that belongs",
                "grace period" in str(err))
        err = Suite.raises(people.suspend, suspender, victim.uid,
                           reason="Checking that a closed account cannot be suspended either.",
                           password=PASSWORD)
        s.check("nor can a closed account be suspended, which would lose the fact that it closed",
                isinstance(err, DirectoryError) and err.status == 409, str(err))
        execute("UPDATE app_users SET status = 'active' WHERE id = %s", [victim.id])

        # -------------------------------------------------------------------
        s.section("correcting a profile, and what cannot be corrected")
        # -------------------------------------------------------------------
        corrector = staff_principal(fx, staff, "platform.users.update")
        people.update_profile(corrector, victim.uid, changes={"full_name": "Corrected Name"},
                              reason="The firm's owner asked us to fix a typo in the name.")
        s.check("a name is corrected",
                fetch_one("SELECT full_name FROM app_users WHERE id = %s",
                          [victim.id])["full_name"] == "Corrected Name")
        s.check("an address is not something this can change",
                isinstance(Suite.raises(people.update_profile, corrector, victim.uid,
                                        changes={"email": "elsewhere@authz-fixture.madhav.test"},
                                        reason="Checking that an address change is refused here."),
                           DirectoryError))
        s.check("…and the address is unchanged",
                fetch_one("SELECT email FROM app_users WHERE id = %s",
                          [victim.id])["email"] == victim.email)

        # -------------------------------------------------------------------
        s.section("seats: a ceiling that evicts nobody")
        # -------------------------------------------------------------------
        seater = staff_principal(fx, staff, "platform.orgs.manage_seats")
        result = orgs.set_seats(seater, firm.uid, limit=2,
                               reason="The contract was signed for two seats, not unlimited.")
        s.check("the limit is lowered below the people already there", result["purchased"] == 2)
        s.check("…and the overage is reported rather than acted on", result["over_by"] == 1,
                str(result))
        s.check("nobody was removed", len(orgs.detail(firm.uid)["members"]) == 3)
        s.check("everyone can still work",
                engine.principal_state(fx.principal(other, firm)).allowed)
        s.check("but nobody else can be added",
                not seats.available(firm.id))
        inviter = staff_principal(fx, staff, "platform.users.invite")
        err = Suite.raises(people.invite, inviter, firm.uid,
                           email=f"new.{fx.run}@authz-fixture.madhav.test", role_key="junior_lawyer",
                           reason="The firm asked us to add their new associate today.")
        s.check("an invitation into a full firm is refused, transactionally",
                err is not None, f"{type(err).__name__}: {err}")
        orgs.set_seats(seater, firm.uid, limit=None,
                       reason="Restoring the unlimited seat count this fixture started with.")
        s.check("unlimited is a real value, not a large number",
                orgs.detail(firm.uid)["seats"]["unlimited"] is True)

        s.section("inviting: one implementation, and only a hash of the token")
        invited = people.invite(inviter, firm.uid,
                                email=f"new.{fx.run}@authz-fixture.madhav.test",
                                role_key="junior_lawyer",
                                reason="The firm asked us to add their new associate today.")
        s.check("the invitation exists", bool(invited.get("uid")))
        row = fetch_one("SELECT token_hash, status FROM org_invitations WHERE invitation_uid::text = %s",
                        [invited["uid"]])
        s.check("the token itself is not stored", len(row["token_hash"]) == 64)
        # Stronger than the assertion this replaces, which read the acceptance
        # link out of the staff response to prove the stored value was only a
        # hash. The link should not be in that response at all: whoever sent
        # the invitation could accept it for an address they control and walk
        # into a customer firm with a role attached. The invitee's email
        # carries it; staff get a note saying so.
        s.check("the acceptance link is not handed back to staff",
                "link" not in invited, sorted(invited))
        s.check("…and the response says where it went",
                "emailed" in str(invited.get("link_note", "")))
        s.check("no value in the staff response contains the stored hash",
                all(row["token_hash"] not in str(v) for v in invited.values()))
        s.check("it holds a seat while it is pending", seats.summary(firm.id)["pending"] == 1)
        s.check("the invitee is emailed a link they set their own password behind",
                bool(fx.outbox(f"new.{fx.run}@authz-fixture.madhav.test", "org_invitation")))

        # -------------------------------------------------------------------
        s.section("roles, ownership and lifecycle")
        # -------------------------------------------------------------------
        member_manager = staff_principal(fx, staff, "platform.orgs.manage_members")
        orgs.set_member_role(member_manager, firm.uid, victim.uid, role_key="admin",
                             reason="The firm promoted them and cannot reach their own settings.")
        s.check("a role is changed",
                [m["role_key"] for m in orgs.detail(firm.uid)["members"]
                 if m["user_uid"] == victim.uid] == ["admin"])
        err = Suite.raises(orgs.set_member_role, member_manager, firm.uid, boss.uid,
                           role_key="junior_lawyer",
                           reason="Checking that the last owner cannot be demoted away.")
        s.check("the last owner's role cannot be taken away",
                isinstance(err, DirectoryError) and err.status == 409, str(err))
        s.check("…and the refusal says what to do instead", "transfer ownership" in str(err))

        transferrer = staff_principal(fx, staff, "platform.orgs.transfer_ownership")
        err = Suite.raises(orgs.transfer_ownership, transferrer, firm.uid, successor_uid=other.uid,
                           reason="The owner has left the firm and cannot sign in any more.",
                           password=PASSWORD)
        s.check("transferring ownership needs a second person, so it is refused here",
                isinstance(err, ApprovalError) and err.status == 501, str(err))
        personal = fetch_one("SELECT org_uid::text AS uid FROM organizations WHERE id = %s",
                             [victim.personal_id])["uid"]
        err = Suite.raises(orgs.transfer_ownership, transferrer, personal, successor_uid=other.uid,
                           reason="Checking that a Personal workspace cannot be handed over.",
                           password=PASSWORD)
        s.check("a Personal workspace cannot be transferred at all",
                isinstance(err, DirectoryError), f"{type(err).__name__}: {err}")
        err = Suite.raises(orgs.set_lifecycle, mover, personal, target="suspended",
                           reason="Checking that a Personal workspace has no lifecycle of its own.",
                           password=PASSWORD)
        s.check("nor does it have a lifecycle of its own — the account is what to suspend",
                isinstance(err, DirectoryError), f"{type(err).__name__}: {err}")
        err = Suite.raises(orgs.set_lifecycle, mover, firm.uid, target="provisioning",
                           reason="Checking that an impossible transition is refused up front.",
                           password=PASSWORD)
        s.check("an impossible transition is refused before any gate, by the lifecycle rules",
                isinstance(err, DirectoryError) and err.status == 409, str(err))
        s.check("…and the refusal names where it can go from here",
                "suspended" in str(err) and "archived" in str(err))

        # -------------------------------------------------------------------
        s.section("classification and domains degrade honestly")
        # -------------------------------------------------------------------
        updater = staff_principal(fx, staff, "platform.orgs.update")
        orgs.update(updater, firm.uid, name=f"Renamed Firm {fx.run}",
                    reason="The firm changed its registered name and asked us to update it.")
        s.check("a name is corrected",
                orgs.detail(firm.uid)["name"] == f"Renamed Firm {fx.run}")
        configured = orgs.profiles_available()
        if configured:
            orgs.update(updater, firm.uid, profile={"sector": "legal", "subtype": "law_firm"},
                        reason="Recording the professional sector this firm practises in.")
            s.check("the sector is recorded beside the organization, not in org_type",
                    orgs.detail(firm.uid)["profile"]["sector"] == "legal")
            s.check("…and org_type is untouched, so the engine reads the same value as before",
                    fetch_one("SELECT org_type FROM organizations WHERE id = %s",
                              [firm.id])["org_type"] == "firm")
            s.check("a sector outside the four ecosystems is refused",
                    isinstance(Suite.raises(orgs.update, updater, firm.uid,
                                            profile={"sector": "astrology"},
                                            reason="Checking that an unknown sector is refused."),
                              DirectoryError))
        else:
            err = Suite.raises(orgs.update, updater, firm.uid, profile={"sector": "legal"},
                               reason="Recording the professional sector this firm practises in.")
            s.check("without organization_profiles.sql, classification answers 501 and says so",
                    isinstance(err, DirectoryError) and err.status == 501, str(err))
            s.check("…and the directory still works without it",
                    orgs.detail(firm.uid)["profiles_configured"] is False)
            s.check("…and names the file to apply", "organization_profiles.sql" in str(err))

        s.section("the sectors offered match the ones the schema accepts")
        schema = (BACKEND / "schema" / "organization_profiles.sql").read_text(encoding="utf-8")
        declared = re.search(r"sector\s+TEXT CHECK \(sector IN \(([^)]+)\)\)", schema)
        s.check("the schema declares a sector list", declared is not None)
        if declared:
            allowed = tuple(re.findall(r"'([a-z]+)'", declared.group(1)))
            s.check("and the service offers exactly those, so a value cannot be refused by the "
                    "database with a message nobody wrote",
                    set(allowed) == set(orgs.SECTORS), f"{allowed} vs {orgs.SECTORS}")
            s.check("every subtype is filed under a sector that exists",
                    set(orgs.SUBTYPES) <= set(allowed), str(set(orgs.SUBTYPES) - set(allowed)))

        # -------------------------------------------------------------------
        s.section("a suspension names its consequence rather than being refused for it")
        # -------------------------------------------------------------------
        from Backend.db import db_cursor as _cursor

        with _cursor() as cur:
            orphans = people.owner_orphans(cur, boss.id)
        s.check("the firm's only owner is reported as one",
                f"Renamed Firm {fx.run}" in orphans, str(orphans))
        with _cursor() as cur:
            s.check("somebody who owns nothing alone is not",
                    people.owner_orphans(cur, victim.id) == [])

        s.section("what each action will ask for, so a screen can ask once")
        from Backend.governance import sensitive

        need = sensitive.requirements("platform.users.suspend")
        s.check("the suspension says it needs a credential and a second person",
                need["step_up"] and need["approval"])
        s.check("…and says neither is configured on this deployment, rather than implying they are",
                need["approvals_configured"] is False and need["step_up_configured"] is False)
        s.check("a reactivation needs neither",
                not sensitive.requirements("platform.users.reactivate")["step_up"]
                and not sensitive.requirements("platform.users.reactivate")["approval"])
    finally:
        execute("UPDATE app_users SET status = 'active' WHERE id = ANY(%s)",
                [[u.id for u in fx.users]])

    s.finish(fx)


if __name__ == "__main__":
    main()
