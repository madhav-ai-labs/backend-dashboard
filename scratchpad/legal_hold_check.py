"""Legal hold: preservation that outranks everything, and hides nothing.

    Backend/.venv/Scripts/python.exe Backend/scratchpad/legal_hold_check.py

What is proved:

* a hold **blocks deletion and purging**, at matter level and at item level;
* a hold **never hides anything** — held work stays listed, readable,
  downloadable and exportable, because a preservation obligation that made
  evidence unreachable would be the opposite of preservation;
* a hold **survives a terminated contract and a frozen workspace**, and
  outranks a platform operator's own purge and the sweep;
* **releasing** it is audited, needs a reason, and only then does deletion
  become possible;
* a hold is **per organization**: one firm's hold protects nothing in another,
  and cannot be placed on another's matter;
* a second hold over the same matter keeps it protected when the first is
  released.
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
from Backend.retention.holds import HoldError  # noqa: E402
from Backend.retention.service import RetentionError  # noqa: E402
from authz_fixture import Fixture, Suite  # noqa: E402


def principal(fx, user, org):
    clear_cache()
    entitlements.clear_cache()
    return fx.principal(user, org)


def main() -> None:
    s = Suite("legal_hold_check")
    fx = Fixture()

    alice = fx.user("Alice")
    erin = fx.user("Erin")
    firm = fx.firm("Chambers Hold", owner=alice)
    other = fx.firm("Chambers Other", owner=erin)
    held_matter = fx.matter(firm, alice, "Matter under hold")
    free_matter = fx.matter(firm, alice, "Matter with no hold")
    doc = fx.document(firm, alice, matter=held_matter, text="Evidence that must be preserved.")
    free_doc = fx.document(firm, alice, matter=free_matter, text="Ordinary document.")
    loose = fx.document(firm, alice, text="A document with no matter.")
    owner = principal(fx, alice, firm)

    # ---------------------------------------------------------------- placing
    s.section("placing a hold")
    s.check("a hold needs a reason",
            isinstance(Suite.raises(holds.place, owner, title="Hold", reason="x",
                                    matter_uid=held_matter.uid), HoldError))
    s.check("…and something to hold",
            isinstance(Suite.raises(holds.place, owner, title="Hold",
                                    reason="Preserve for the regulator's request."), HoldError))
    hold = holds.place(owner, title="Regulator request 2026-11", matter_uid=held_matter.uid,
                       reason="Preservation notice received; everything on this matter must be kept.",
                       reference="REG-2026-11")
    s.check("the hold is placed", hold["status"] == "active" and hold["uid"], hold)
    s.check("it is mirrored onto the matter, so every resolver carries it",
            fetch_one("SELECT legal_hold_id FROM workspace_matters WHERE id = %s",
                      [held_matter.id])["legal_hold_id"] is not None)
    s.check("it is audited with its reason",
            fetch_one("SELECT count(*) AS n FROM audit_events WHERE organization_id = %s AND event_type = %s",
                      [firm.id, "LEGAL_HOLD_PLACED"])["n"] == 1)
    s.check("a member without policy.manage cannot place one",
            isinstance(Suite.raises(holds.place, principal(fx, fx.user("Junior"), firm), title="Mine",
                                    reason="I would like to place a hold please.",
                                    matter_uid=held_matter.uid), (AccessDenied, HoldError)))
    s.check("…and nobody can place one on another organization's matter",
            isinstance(Suite.raises(holds.place, principal(fx, erin, other), title="Theirs",
                                    reason="Trying to hold a matter in another firm.",
                                    matter_uid=held_matter.uid), HoldError))

    # ---------------------------------------------------------------- it hides nothing
    s.section("a hold hides nothing")
    owner = principal(fx, alice, firm)
    target = res.document(doc.uid)
    s.check("the held document still reads", engine.authorize(owner, "document.view", target).allowed)
    s.check("…still downloads", engine.authorize(owner, "document.download", target).allowed)
    s.check("…still exports", engine.authorize(owner, "document.export", target).allowed)
    s.check("…still accepts work (a hold is not a freeze)",
            engine.authorize(owner, "document.edit", target).allowed)
    sql, params = engine.scope_sql(owner, "document", "view", "d")
    listed = [r["id"] for r in fetch_all(f"SELECT d.id FROM workspace_documents d WHERE {sql}", params)]
    s.check("…and is still in the list", doc.id in listed)
    s.check("the matter itself still reads",
            engine.authorize(owner, "matter.view", res.matter(held_matter.uid)).allowed)

    # ---------------------------------------------------------------- it blocks deletion
    s.section("a hold blocks deletion")
    s.check("the held document cannot be deleted",
            engine.authorize(owner, "document.delete", target).reason == "LEGAL_HOLD")
    s.check("the held matter cannot be deleted",
            engine.authorize(owner, "matter.delete", res.matter(held_matter.uid)).reason == "LEGAL_HOLD")
    s.check("a document in another matter is unaffected",
            engine.authorize(owner, "document.delete", res.document(free_doc.uid)).allowed)
    s.check("`blocks` names the hold that applies",
            (holds.blocks("document", doc.id, matter_id=held_matter.id) or {}).get("title")
            == "Regulator request 2026-11")
    s.check("…and finds none for the free matter",
            holds.blocks("document", free_doc.id, matter_id=free_matter.id) is None)

    # ---------------------------------------------------------------- it blocks purging
    s.section("a hold outranks retention")
    service.schedule(owner, "document", doc.uid, state="archived")
    service.schedule(principal(fx, alice, firm), "document", doc.uid, state="marked_for_deletion",
                     reason="scheduled before the hold was known")
    with db_cursor(commit=True) as cur:
        cur.execute("UPDATE retention_states SET purge_after = NOW() - INTERVAL '1 day' "
                    "WHERE resource_type = 'document' AND resource_id = %s", [doc.id])
    refused = Suite.raises(service.purge, principal(fx, alice, firm), "document", doc.uid, reason="due")
    s.check("a due purge is refused", isinstance(refused, RetentionError) and refused.code == "legal_hold",
            getattr(refused, "code", refused))
    s.check("…and says which hold", "Regulator request" in str(refused))
    s.check("the payload is untouched",
            fetch_one("SELECT extracted_text FROM workspace_documents WHERE id = %s",
                      [doc.id])["extracted_text"] is not None)
    swept = service.sweep()
    s.check("the sweep refuses it too", any(i["uid"] == doc.uid for i in swept["held"]), swept)
    s.check("…and reports it as held rather than failing quietly",
            all(i["reason"] == "legal_hold" for i in swept["held"]))
    s.check("the payload is still untouched after the sweep",
            fetch_one("SELECT extracted_text FROM workspace_documents WHERE id = %s",
                      [doc.id])["extracted_text"] is not None)

    # ---------------------------------------------------------------- it survives everything
    s.section("a hold survives termination")
    fx.entitle(firm, "legacy", billing_status="terminated")
    from Backend.authz import lifecycle

    with db_cursor(commit=True) as cur:
        lifecycle.transition(cur, firm.id, "terminated", reason="contract ended")
    clear_cache()
    entitlements.clear_cache()
    s.check("the workspace is frozen and terminated",
            entitlements.load(firm.id).access_mode == "frozen")
    s.check("the hold is still in force",
            holds.blocks("document", doc.id, matter_id=held_matter.id) is not None)
    still_refused = Suite.raises(service.purge, None, "document", doc.uid, reason="platform cleanup")
    s.check("even a platform purge with no principal is refused",
            isinstance(still_refused, RetentionError) and still_refused.code == "legal_hold")
    s.check("the evidence is still readable for the people entitled to it",
            engine.authorize(principal(fx, alice, firm), "document.view", res.document(doc.uid)).allowed)
    with db_cursor(commit=True) as cur:
        cur.execute("UPDATE organizations SET lifecycle_state = 'active' WHERE id = %s", [firm.id])
    fx.entitle(firm, "legacy")

    # ---------------------------------------------------------------- item-level
    s.section("an item-level hold, with no matter")
    item_hold = holds.place(principal(fx, alice, firm), title="One document",
                            reason="Only this single document is under preservation.",
                            resources=[{"type": "document", "uid": loose.uid}])
    s.check("it is placed with its item", item_hold["items"] == 1)
    s.check("the item is held",
            holds.blocks("document", loose.id, matter_id=None) is not None)
    s.check("…and cannot be deleted",
            engine.authorize(principal(fx, alice, firm), "document.delete",
                             res.document(loose.uid)).reason in ("LEGAL_HOLD", "RESOURCE_ACCESS_DENIED"))
    s.check("another document is not",
            holds.blocks("document", free_doc.id, matter_id=free_matter.id) is None)

    # ---------------------------------------------------------------- release
    s.section("releasing")
    s.check("a release needs a reason",
            isinstance(Suite.raises(holds.release, principal(fx, alice, firm), hold["uid"], reason="x"),
                       HoldError))
    second = holds.place(principal(fx, alice, firm), title="Second notice", matter_uid=held_matter.uid,
                         reason="A second preservation notice over the same matter.")
    holds.release(principal(fx, alice, firm), hold["uid"], reason="The regulator withdrew the notice.")
    s.check("the first hold is released",
            fetch_one("SELECT status FROM legal_holds WHERE hold_uid::text = %s",
                      [hold["uid"]])["status"] == "released")
    s.check("…but the matter is still held by the second",
            holds.blocks("document", doc.id, matter_id=held_matter.id) is not None)
    s.check("…so a purge is still refused",
            isinstance(Suite.raises(service.purge, principal(fx, alice, firm), "document", doc.uid),
                       RetentionError))
    holds.release(principal(fx, alice, firm), second["uid"], reason="Both notices are now withdrawn.")
    s.check("with every hold released the matter is free",
            holds.blocks("document", doc.id, matter_id=held_matter.id) is None)
    s.check("…and the mirror is cleared",
            fetch_one("SELECT legal_hold_id FROM workspace_matters WHERE id = %s",
                      [held_matter.id])["legal_hold_id"] is None)
    s.check("the release is audited with its reason",
            fetch_one("SELECT count(*) AS n FROM audit_events WHERE organization_id = %s AND event_type = %s",
                      [firm.id, "LEGAL_HOLD_RELEASED"])["n"] == 2)
    purged = service.purge(principal(fx, alice, firm), "document", doc.uid, reason="hold lifted")
    s.check("only now does the purge go through", purged["state"] == "deleted")
    s.check("…and the row is still a tombstone",
            fetch_one("SELECT count(*) AS n FROM workspace_documents WHERE id = %s", [doc.id])["n"] == 1)
    s.check("releasing an already released hold is refused",
            isinstance(Suite.raises(holds.release, principal(fx, alice, firm), hold["uid"],
                                    reason="Trying to release it twice."), HoldError))

    # ---------------------------------------------------------------- isolation
    s.section("holds are per organization")
    erins = principal(fx, erin, other)
    s.check("another organization's holds are not listed",
            all(h["uid"] != second["uid"] for h in holds.list_holds(erins, include_released=True)))
    s.check("…and cannot be released from there",
            isinstance(Suite.raises(holds.release, erins, second["uid"],
                                    reason="Releasing another firm's hold."), HoldError))

    s.finish(fx)


if __name__ == "__main__":
    main()
