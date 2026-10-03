"""Organization and user lifecycle: states, transitions, and what each one costs.

    Backend/.venv/Scripts/python.exe Backend/scratchpad/lifecycle_check.py

The rules under test:

* A **half-provisioned** organization is not a place anyone works — the engine
  refuses it, the context switcher does not list it, and a session asking for
  it falls back to the user's own Personal workspace, never to another firm.
* **Suspending** an organization denies work and **deletes nothing**;
  reactivating restores it without recreating anything.
* **Terminating** is the end of the commercial relationship and still not a
  deletion: reading and export continue, and retention decides separately.
* Illegal transitions are refused **before** any write.
* **Ownership transfer** moves administration, not the work: the organization
  still owns its matters, and the previous owner is not left stranded.
* A user's own lifecycle (invited → active → suspended → departed) keeps their
  Personal workspace entirely untouched.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import authz_http  # noqa: E402,F401  (first: sets AUTH_DISABLED=false)

from Backend.authz import admin, contexts, engine, entitlements, lifecycle  # noqa: E402
from Backend.authz.admin import AdminError  # noqa: E402
from Backend.authz.principal import clear_cache, context_is_usable, resolve_context, user_principal  # noqa: E402
from Backend.db import db_cursor, fetch_all, fetch_one  # noqa: E402
from authz_fixture import Fixture, Suite  # noqa: E402


def ctx_row(org_id: int) -> dict:
    return fetch_one("SELECT id, org_type, status, lifecycle_state, owner_user_id FROM organizations WHERE id = %s",
                     [org_id])


def principal(user, org):
    clear_cache()
    entitlements.clear_cache()
    return user_principal(user.id, org.id)


def main() -> None:
    s = Suite("lifecycle_check")
    fx = Fixture()
    api = authz_http.Api()

    alice = fx.user("Alice")
    bob = fx.user("Bob")
    carol = fx.user("Carol")
    firm = fx.firm("Chambers Lifecycle", owner=alice)
    fx.member(firm, bob, "partner")
    fx.member(firm, carol, "admin")
    matter = fx.matter(firm, alice, "Lifecycle matter")
    # Bob is staffed on it, so "suspended denies / reactivated restores" is
    # tested on someone whose access comes from an assignment, not ownership.
    fx.assign(firm, matter, bob, "co_counsel")
    doc = fx.document(firm, alice, matter=matter)

    # ---------------------------------------------------------------- the machine
    s.section("the state machine refuses what it cannot do")
    s.check("a new organization is active", ctx_row(firm.id)["lifecycle_state"] == "active")
    s.check("active cannot go back to provisioning",
            isinstance(Suite.raises(lifecycle.assert_transition, "active", "provisioning"),
                       lifecycle.LifecycleError))
    s.check("a terminated organization has nowhere left to go",
            isinstance(Suite.raises(lifecycle.assert_transition, "terminated", "active"),
                       lifecycle.LifecycleError))
    s.check("an unknown state is refused",
            isinstance(Suite.raises(lifecycle.assert_transition, "active", "banished"),
                       lifecycle.LifecycleError))
    s.check("asking for the state it is already in is a no-op, not an error",
            lifecycle.assert_transition("active", "active") is None)

    # ---------------------------------------------------------------- provisioning
    s.section("a half-provisioned organization is not a place to work")
    fx.lifecycle(firm, "provisioning")
    s.check("the context cannot be entered at all", not context_is_usable(ctx_row(firm.id), alice.id))
    p_alice = principal(alice, firm)
    s.check("even the owner cannot read a document in it",
            engine.authorize(p_alice, "document.view", doc).reason in ("ORG_LIFECYCLE", "CONTEXT_MISMATCH"))
    s.check("it is not offered in the context switcher",
            all(c["uid"] != firm.uid for c in contexts.list_contexts(alice.id)))
    s.check("a session asking for it lands in the user's own Personal workspace",
            resolve_context(alice.id, hint_uid=firm.uid, session_org_id=firm.id) == alice.personal_id)
    s.check("…and never in somebody else's organization",
            resolve_context(alice.id, hint_uid=firm.uid, session_org_id=firm.id) != firm.id)
    s.check("nothing was deleted while it was unusable",
            fetch_one("SELECT count(*) AS n FROM workspace_documents WHERE id = %s", [doc.id])["n"] == 1)

    # ---------------------------------------------------------------- recovery
    s.section("provisioning can fail and be resumed")
    with db_cursor(commit=True) as cur:
        lifecycle.transition(cur, firm.id, "provisioning_failed", reason="a step failed")
    s.check("a failed provisioning is still unusable", not context_is_usable(ctx_row(firm.id), alice.id))
    with db_cursor(commit=True) as cur:
        lifecycle.transition(cur, firm.id, "provisioning", reason="retrying")
        lifecycle.transition(cur, firm.id, "ready", reason="steps complete")
    s.check("a ready organization is usable by its members", context_is_usable(ctx_row(firm.id), alice.id))
    with db_cursor(commit=True) as cur:
        result = lifecycle.transition(cur, firm.id, "active", reason="handed over")
    s.check("activation is recorded with its previous state", result["previous"] == "ready")
    s.check("the owner can work again", engine.authorize(principal(alice, firm), "document.view", doc).allowed)

    # ---------------------------------------------------------------- suspension
    s.section("suspension denies work and deletes nothing")
    admin.change_lifecycle(principal(alice, firm), "suspended", reason="non-payment dispute")
    s.check("the organization is suspended", ctx_row(firm.id)["lifecycle_state"] == "suspended")
    s.check("nobody can open its content",
            engine.authorize(principal(bob, firm), "document.view", doc).reason == "ORG_LIFECYCLE")
    s.check("…not even its owner", engine.authorize(principal(alice, firm), "document.view", doc).reason
            == "ORG_LIFECYCLE")
    s.check("…and nothing can be written",
            engine.authorize(principal(alice, firm), "document.edit", doc).reason == "ORG_LIFECYCLE")
    # The lockout this suite found: an owner who cannot reach their own
    # suspended organization cannot export from it or lift the suspension.
    s.check("the owner can still read the audit trail",
            engine.authorize_capability(principal(alice, firm), "audit.view").allowed)
    s.check("…and can still export the firm's data",
            engine.authorize_capability(principal(alice, firm), "export.create").allowed)
    s.check("…but cannot invite anyone into a suspended organization",
            not engine.authorize_capability(principal(alice, firm), "member.manage").allowed)
    s.check("the matter is still there",
            fetch_one("SELECT count(*) AS n FROM workspace_matters WHERE id = %s", [matter.id])["n"] == 1)
    s.check("the audit trail records who suspended it and why",
            fetch_one("SELECT count(*) AS n FROM audit_events WHERE organization_id = %s AND event_type = %s",
                      [firm.id, "ORGANIZATION_SUSPENDED"])["n"] >= 1)
    s.check("a suspended organization's members keep their own Personal workspace",
            context_is_usable(ctx_row(bob.personal_id), bob.id))
    admin.change_lifecycle(principal(alice, firm), "active", reason="resolved")
    s.check("reactivating restores it with no recreation", ctx_row(firm.id)["lifecycle_state"] == "active")
    s.check("…and the work is untouched", engine.authorize(principal(bob, firm), "document.view", doc).allowed)

    # ---------------------------------------------------------------- archive
    s.section("archiving is reversible; termination is not a deletion")
    admin.change_lifecycle(principal(alice, firm), "archived", reason="closed by agreement")
    s.check("an archived organization is readable, so it can be wound down",
            engine.authorize(principal(alice, firm), "document.view", doc).allowed)
    s.check("…and exportable", engine.authorize(principal(alice, firm), "document.export", doc).allowed)
    s.check("…but accepts no new work",
            engine.authorize(principal(alice, firm), "document.edit", doc).reason == "ORG_LIFECYCLE")
    admin.change_lifecycle(principal(alice, firm), "active", reason="reopened")
    s.check("…and can be reopened", ctx_row(firm.id)["lifecycle_state"] == "active")
    s.check("an organization cannot terminate itself from the inside",
            isinstance(Suite.raises(admin.change_lifecycle, principal(alice, firm), "terminated"), AdminError))
    with db_cursor(commit=True) as cur:
        lifecycle.transition(cur, firm.id, "terminated", reason="contract ended")
    s.check("a terminated organization still reads",
            engine.authorize(principal(alice, firm), "document.view", doc).allowed)
    s.check("…and still exports — Rule 11: expiry must not cost the customer their data",
            engine.authorize_capability(principal(alice, firm), "export.create").allowed)
    s.check("…but administers nothing",
            not engine.authorize_capability(principal(alice, firm), "org.manage").allowed)
    s.check("…and every row is still there",
            fetch_one("SELECT count(*) AS n FROM workspace_documents WHERE id = %s", [doc.id])["n"] == 1)
    s.check("…and it has nowhere further to go",
            isinstance(Suite.raises(_transition, firm.id, "active"), lifecycle.LifecycleError))
    with db_cursor(commit=True) as cur:
        cur.execute("UPDATE organizations SET lifecycle_state = 'active' WHERE id = %s", [firm.id])

    # ---------------------------------------------------------------- ownership
    s.section("ownership transfer moves administration, not the work")
    clear_cache()
    result = admin.transfer_ownership(principal(alice, firm), carol.uid, reason="Alice is retiring")
    s.check("the successor is the owner", result["owner_uid"] == carol.uid)
    s.check("…which the database agrees with",
            fetch_one("SELECT r.key FROM organization_members m JOIN authz_roles r ON r.id = m.role_id "
                      "WHERE m.organization_id = %s AND m.user_id = %s", [firm.id, carol.id])["key"] == "owner")
    s.check("the previous owner keeps a working role, not nothing",
            fetch_one("SELECT r.key FROM organization_members m JOIN authz_roles r ON r.id = m.role_id "
                      "WHERE m.organization_id = %s AND m.user_id = %s", [firm.id, alice.id])["key"] == "admin")
    s.check("the organization still owns its matter",
            fetch_one("SELECT organization_id FROM workspace_matters WHERE id = %s",
                      [matter.id])["organization_id"] == firm.id)
    s.check("it is audited", fetch_one(
        "SELECT count(*) AS n FROM audit_events WHERE organization_id = %s AND event_type = %s",
        [firm.id, "OWNERSHIP_TRANSFERRED"])["n"] >= 1)
    s.check("a non-member cannot be made the owner",
            isinstance(Suite.raises(admin.transfer_ownership, principal(carol, firm), bob.personal_uid),
                       AdminError))
    s.check("transferring to yourself is refused",
            isinstance(Suite.raises(admin.transfer_ownership, principal(carol, firm), carol.uid), AdminError))
    s.check("an admin without the capability cannot transfer ownership",
            isinstance(Suite.raises(admin.transfer_ownership, principal(alice, firm), bob.uid), Exception))

    # ---------------------------------------------------------------- user lifecycle
    s.section("a person's lifecycle never touches their Personal workspace")
    owner = principal(carol, firm)
    admin.set_member_status(owner, bob.uid, "suspended", reason="investigation")
    s.check("a suspended member cannot work in the organization",
            not engine.authorize(principal(bob, firm), "document.view", doc).allowed)
    s.check("…but their own Personal workspace is untouched",
            engine.authorize_capability(user_principal(bob.id, bob.personal_id), "matter.create").allowed)
    s.check("…and their firm sessions were revoked",
            fetch_one("SELECT count(*) AS n FROM auth_sessions WHERE user_id = %s AND organization_id = %s "
                      "AND revoked_at IS NULL", [bob.id, firm.id])["n"] == 0)
    admin.set_member_status(owner, bob.uid, "active", reason="cleared")
    s.check("reactivating restores their access",
            engine.authorize(principal(bob, firm), "document.view", doc).allowed)
    report = admin.offboard(owner, bob.uid, reason="resigned")
    s.check("offboarding is one transaction with a report", isinstance(report, dict))
    s.check("the person is departed, not deleted",
            fetch_one("SELECT status FROM organization_members WHERE organization_id = %s AND user_id = %s",
                      [firm.id, bob.id])["status"] == "departed")
    s.check("their account survives", fetch_one("SELECT status FROM app_users WHERE id = %s",
                                                [bob.id])["status"] != "deleted")
    s.check("their Personal workspace still works",
            engine.authorize_capability(user_principal(bob.id, bob.personal_id), "matter.create").allowed)
    s.check("the organization kept the work",
            fetch_one("SELECT count(*) AS n FROM workspace_documents WHERE id = %s", [doc.id])["n"] == 1)

    s.finish(fx)


def _transition(org_id: int, target: str):
    with db_cursor(commit=True) as cur:
        return lifecycle.transition(cur, org_id, target)


if __name__ == "__main__":
    main()
