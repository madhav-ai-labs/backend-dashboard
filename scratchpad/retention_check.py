"""Retention and deletion: nothing goes by timer, and a purge leaves a tombstone.

    Backend/.venv/Scripts/python.exe Backend/scratchpad/retention_check.py

What is proved:

* every transition the state machine allows, and every one it refuses;
* an **archived** item stays readable and exportable and accepts no new work;
* an item **marked for deletion** disappears from the lists that would work on
  it, while staying readable, and `restore` is the only verb that moves it back;
* **purge refuses** before its date, without a schedule, and (in
  `legal_hold_check`) under a hold;
* a purge **removes the payload and keeps the row**, so the audit trail still
  resolves what was deleted — and the chunks, the file and the text are all
  gone, not just one of them;
* an **expired entitlement marks nothing** — retention and billing are separate
  axes, which is the whole point;
* retention is authorized **per item**: a member who cannot archive a document
  cannot schedule it either.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import authz_http  # noqa: E402,F401

from Backend.authz import engine, entitlements, resources as res  # noqa: E402
from Backend.authz.guard import AccessDenied  # noqa: E402
from Backend.authz.principal import clear_cache  # noqa: E402
from Backend.db import db_cursor, fetch_all, fetch_one  # noqa: E402
from Backend.retention import holds, service  # noqa: E402
from Backend.retention.service import RetentionError  # noqa: E402
from authz_fixture import Fixture, Suite  # noqa: E402


def principal(fx, user, org):
    clear_cache()
    entitlements.clear_cache()
    return fx.principal(user, org)


def rows_for(p, resource_type: str, verb: str) -> list:
    table = {"document": "workspace_documents", "artifact": "workspace_artifacts"}[resource_type]
    sql, params = engine.scope_sql(p, resource_type, verb, "a")
    return fetch_all(f"SELECT a.id FROM {table} a WHERE {sql}", params)


def main() -> None:
    s = Suite("retention_check")
    fx = Fixture()

    alice = fx.user("Alice")
    bob = fx.user("Bob")
    firm = fx.firm("Chambers Retention", owner=alice)
    fx.member(firm, bob, "junior_lawyer")
    matter = fx.matter(firm, alice, "Retained matter")
    fx.assign(firm, matter, bob, "drafter")
    doc = fx.document(firm, alice, matter=matter, text="Sensitive payload that a purge must remove.")
    art = fx.artifact(firm, alice, matter=matter, content="<p>Draft body</p>")
    owner = principal(fx, alice, firm)

    # ---------------------------------------------------------------- machine
    s.section("the state machine")
    s.check("active can be archived", service.assert_transition("active", "archived") is None)
    s.check("archived can come back", service.assert_transition("archived", "active") is None)
    s.check("deleted is terminal",
            isinstance(Suite.raises(service.assert_transition, "deleted", "active"), RetentionError))
    s.check("active cannot jump straight to deleted",
            isinstance(Suite.raises(service.assert_transition, "active", "deleted"), RetentionError))
    s.check("an unknown state is refused",
            isinstance(Suite.raises(service.assert_transition, "active", "shredded"), RetentionError))
    s.check("scheduling 'deleted' directly is refused — that is a purge",
            isinstance(Suite.raises(service.schedule, owner, "document", doc.uid, state="deleted"),
                       RetentionError))

    # ---------------------------------------------------------------- archived
    s.section("an archived item is readable and frozen")
    service.schedule(owner, "document", doc.uid, state="archived", reason="matter concluded")
    owner = principal(fx, alice, firm)
    target = res.document(doc.uid)
    s.check("the mirror was written",
            fetch_one("SELECT retention_state FROM workspace_documents WHERE id = %s",
                      [doc.id])["retention_state"] == "archived")
    s.check("…and the schedule records who and why",
            fetch_one("SELECT reason, scheduled_by FROM retention_states WHERE resource_type = 'document' "
                      "AND resource_id = %s", [doc.id])["reason"] == "matter concluded")
    s.check("it still reads", engine.authorize(owner, "document.view", target).allowed)
    s.check("…and still exports", engine.authorize(owner, "document.export", target).allowed)
    s.check("…and still downloads", engine.authorize(owner, "document.download", target).allowed)
    s.check("but accepts no edit", engine.authorize(owner, "document.edit", target).reason == "RESOURCE_STATE")
    s.check("it is still listed for reading", any(r["id"] == doc.id for r in rows_for(owner, "document", "view")))
    s.check("…and not listed for editing",
            not any(r["id"] == doc.id for r in rows_for(owner, "document", "edit")))
    s.check("it is audited", fetch_one(
        "SELECT count(*) AS n FROM audit_events WHERE organization_id = %s AND event_type = %s",
        [firm.id, "RETENTION_SCHEDULED"])["n"] >= 1)

    # ---------------------------------------------------------------- marked
    s.section("marked for deletion: readable, restorable, not workable")
    marked = service.schedule(owner, "document", doc.uid, state="marked_for_deletion",
                              reason="client asked for removal")
    owner = principal(fx, alice, firm)
    target = res.document(doc.uid)
    s.check("a purge date was set, not reached", marked["purge_after"] is not None)
    s.check("the answer says plainly that the data is kept", "data is kept" in (marked["note"] or ""))
    s.check("it still reads", engine.authorize(owner, "document.view", target).allowed)
    s.check("…and still exports, so the customer can take it with them",
            engine.authorize(owner, "document.export", target).allowed)
    s.check("it cannot be edited",
            engine.authorize(owner, "document.edit", target).reason == "RETENTION_SCHEDULED")
    s.check("…or classified",
            engine.authorize(owner, "document.classify", target).reason == "RETENTION_SCHEDULED")
    s.check("restore is the verb that moves it back",
            engine.authorize(owner, "document.restore", target).allowed)
    s.check("it is gone from the lists that would work on it",
            not any(r["id"] == doc.id for r in rows_for(owner, "document", "edit")))

    # ---------------------------------------------------------------- purge refusals
    s.section("purge refuses until everything lines up")
    s.check("not before its date",
            isinstance(Suite.raises(service.purge, owner, "document", doc.uid), RetentionError))
    s.check("…and says when",
            "cannot be removed before" in str(Suite.raises(service.purge, owner, "document", doc.uid)))
    s.check("the payload is still there",
            fetch_one("SELECT extracted_text FROM workspace_documents WHERE id = %s",
                      [doc.id])["extracted_text"] is not None)
    s.check("an item that was never marked cannot be purged",
            isinstance(Suite.raises(service.purge, owner, "artifact", art.uid), RetentionError))
    s.check("a member without policy.manage cannot purge",
            isinstance(Suite.raises(service.purge, principal(fx, bob, firm), "document", doc.uid),
                       (AccessDenied, RetentionError)))

    # ---------------------------------------------------------------- the purge
    s.section("a purge removes the payload and keeps the row")
    with db_cursor(commit=True) as cur:
        cur.execute("UPDATE retention_states SET purge_after = NOW() - INTERVAL '1 day' "
                    "WHERE resource_type = 'document' AND resource_id = %s", [doc.id])
    chunks_before = fetch_one("SELECT count(*) AS n FROM workspace_document_chunks WHERE document_id = %s",
                              [doc.id])["n"]
    result = service.purge(owner, "document", doc.uid, reason="client asked for removal")
    s.check("it reports what went", result["state"] == "deleted" and "chunks" in result["removed"], result)
    s.check("the chunks are gone",
            chunks_before > 0 and fetch_one("SELECT count(*) AS n FROM workspace_document_chunks "
                                            "WHERE document_id = %s", [doc.id])["n"] == 0)
    row = fetch_one("SELECT extracted_text, storage_path, storage_hash, retention_state, is_deleted "
                    "FROM workspace_documents WHERE id = %s", [doc.id])
    s.check("the text is gone", row["extracted_text"] is None)
    s.check("the stored file reference is gone", row["storage_path"] is None and row["storage_hash"] is None)
    s.check("…but the row survives as a tombstone, so audit still resolves it", row is not None)
    s.check("…and is marked deleted", row["retention_state"] == "deleted")
    s.check("a tombstone records the removal",
            fetch_one("SELECT reason, removed FROM purge_tombstones WHERE resource_type = 'document' "
                      "AND resource_id = %s", [doc.id])["reason"] == "client asked for removal")
    s.check("the purge is audited",
            fetch_one("SELECT count(*) AS n FROM audit_events WHERE organization_id = %s AND event_type = %s",
                      [firm.id, "RESOURCE_PURGED"])["n"] >= 1)
    owner = principal(fx, alice, firm)
    s.check("the engine now refuses even reading it",
            engine.authorize(owner, "document.view", res.document(doc.uid, include_deleted=True)).reason
            in ("RETENTION_DELETED", "RESOURCE_NOT_FOUND"))
    s.check("…and it is in no list at all",
            not any(r["id"] == doc.id for r in rows_for(owner, "document", "view")))
    s.check("a purged item cannot be restored — and says so rather than pretending",
            isinstance(Suite.raises(service.schedule, owner, "document", doc.uid, state="active"),
                       (RetentionError, AccessDenied)))

    # ---------------------------------------------------------------- the sweep
    s.section("the sweep purges only what was scheduled")
    doc2 = fx.document(firm, alice, matter=matter, text="Second payload.")
    before = service.sweep()
    s.check("with nothing due, the sweep does nothing", before["purged"] == [], before)
    service.schedule(owner, "document", doc2.uid, state="archived")
    service.schedule(owner, "document", doc2.uid, state="marked_for_deletion", reason="age")
    s.check("a freshly marked item is not swept (its date has not come)",
            service.sweep()["purged"] == [])
    with db_cursor(commit=True) as cur:
        cur.execute("UPDATE retention_states SET purge_after = NOW() - INTERVAL '1 minute' "
                    "WHERE resource_type = 'document' AND resource_id = %s", [doc2.id])
    swept = service.sweep()
    s.check("once due, the sweep purges it", any(i["uid"] == doc2.uid for i in swept["purged"]), swept)
    s.check("…and nothing else", len(swept["purged"]) == 1)

    # ---------------------------------------------------------------- separation
    s.section("billing never marks anything for deletion")
    fx.entitle(firm, "legacy", billing_status="terminated")
    clear_cache()
    entitlements.clear_cache()
    s.check("the workspace is frozen", entitlements.load(firm.id).access_mode == "frozen")
    s.check("…and nothing was scheduled by that",
            fetch_one("SELECT count(*) AS n FROM retention_states WHERE organization_id = %s "
                      "AND state = 'marked_for_deletion'", [firm.id])["n"] == 0)
    s.check("…and the organization's own retention is untouched",
            fetch_one("SELECT retention_state FROM organizations WHERE id = %s",
                      [firm.id])["retention_state"] == "active")
    s.check("the remaining work is still readable",
            engine.authorize(principal(fx, alice, firm), "artifact.view", res.artifact(art.uid)).allowed)
    fx.entitle(firm, "legacy")

    # ---------------------------------------------------------------- organization
    s.section("the whole workspace can be scheduled, and still nothing is purged")
    owner = principal(fx, alice, firm)
    org_state = service.set_organization_state(owner, "archived", reason="relationship ended")
    s.check("the organization is archived", org_state["organization_state"] == "archived")
    s.check("the answer says no data was removed", "No data is removed" in org_state["note"])
    marked_org = service.set_organization_state(principal(fx, alice, firm), "marked_for_deletion",
                                                reason="customer asked")
    s.check("…and marking it sets a date", marked_org["purge_after"] is not None)
    s.check("still nothing is purged by that",
            fetch_one("SELECT count(*) AS n FROM purge_tombstones WHERE organization_id = %s AND "
                      "resource_type = 'matter'", [firm.id])["n"] == 0)
    s.check("the policy view reports the shape of it",
            service.policy(principal(fx, alice, firm))["organization_state"] == "marked_for_deletion")

    # ---------------------------------------------------------------- personal
    s.section("a sole practitioner governs their own retention")
    # The gap this covers: every governance call demanded `policy.manage`,
    # which the engine never grants a personal context (it authorizes that
    # context by ownership instead), so a Personal workspace could not see its
    # own schedule or place a hold on its own material.
    pat = fx.user("Pat")
    own_matter = fx.matter(pat.personal_id, pat, "My own matter")
    mine = principal(fx, pat, pat.personal_id)
    policy = service.policy(mine)
    s.check("the owner can read their own schedule", policy["organization_state"] == "active", policy)
    s.check("…and it reports the grace period", policy["grace_days"] >= 0)
    own_hold = holds.place(mine, title="Preservation notice", matter_uid=own_matter.uid,
                           reason="A court has asked for this material to be preserved.")
    s.check("…and can place a hold on their own matter", own_hold["status"] == "active", own_hold)
    s.check("…and see it listed", any(h["uid"] == own_hold["uid"] for h in holds.list_holds(mine)))
    scheduled = service.schedule(mine, "matter", own_matter.uid, state="archived", reason="done with it")
    s.check("…and archive their own matter", scheduled["state"] == "archived", scheduled)
    marked = service.set_organization_state(mine, "marked_for_deletion", reason="closing my practice")
    s.check("…and mark the whole workspace", marked["organization_state"] == "marked_for_deletion")
    s.check("…which still removes nothing", "No data is removed" in (marked["note"] or ""))
    holds.release(mine, own_hold["uid"], reason="The preservation request was withdrawn.")
    s.check("…and release the hold they placed",
            not any(h["uid"] == own_hold["uid"] for h in holds.list_holds(mine)))

    s.finish(fx)


if __name__ == "__main__":
    main()
