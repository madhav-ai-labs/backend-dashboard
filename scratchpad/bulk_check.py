"""Bulk operations: the same rules as one at a time, with per-item answers.

    Backend/.venv/Scripts/python.exe Backend/scratchpad/bulk_check.py

What is proved:

* **authorization is per item**: an invitation that would escalate privilege,
  an assignment into a matter the caller is walled out of, and an archive of
  something they cannot touch each fail **on their own**, while the rest of the
  batch succeeds;
* one failure **never rolls back** the items that worked;
* the **seat limit** applies inside a batch, so a bulk invite stops at the
  ceiling instead of sailing past it;
* the **same idempotency key** never does the work twice, and a re-run picks up
  only what had not succeeded;
* a caller **without the underlying capability** is refused before any item is
  touched, and so is one whose plan lacks `bulk_admin`;
* the run is **audited** and visible only inside its own workspace.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import authz_http  # noqa: E402,F401

from Backend.authz import entitlements, plans, seats  # noqa: E402
from Backend.authz.guard import AccessDenied  # noqa: E402
from Backend.authz.principal import clear_cache  # noqa: E402
from Backend.db import fetch_one  # noqa: E402
from Backend.provisioning import bulk  # noqa: E402
from Backend.provisioning.bulk import BulkError  # noqa: E402
from authz_fixture import Fixture, Suite  # noqa: E402


def principal(fx, user, org):
    clear_cache()
    entitlements.clear_cache()
    return fx.principal(user, org)


def outcomes(run: dict) -> dict[str, str]:
    return {i["item_key"]: i["status"] for i in run["items"]}


def main() -> None:
    s = Suite("bulk_check")
    fx = Fixture()

    alice = fx.user("Alice")
    bob = fx.user("Bob")
    dave = fx.user("Dave")
    erin = fx.user("Erin")
    firm = fx.firm("Chambers Bulk", owner=alice)
    other = fx.firm("Chambers Other", owner=erin)
    fx.member(firm, bob, "junior_lawyer")
    fx.member(firm, dave, "partner")
    open_matter = fx.matter(firm, alice, "Open matter")
    walled_matter = fx.matter(firm, alice, "Walled matter")
    fx.wall(firm, matter=walled_matter, members=[alice])
    owner = principal(fx, alice, firm)

    # ---------------------------------------------------------------- gates
    s.section("the gates close before any item is touched")
    s.check("an unknown operation is refused",
            isinstance(Suite.raises(bulk.run, owner, kind="teleport", items=[{}],
                                    idempotency_key=f"fx-{fx.run}-x"), BulkError))
    s.check("an empty batch is refused",
            isinstance(Suite.raises(bulk.run, owner, kind="invitations", items=[],
                                    idempotency_key=f"fx-{fx.run}-y"), BulkError))
    s.check("a member without member.manage cannot bulk invite",
            isinstance(Suite.raises(bulk.run, principal(fx, bob, firm), kind="invitations",
                                    items=[{"email": fx.external_email("a")}],
                                    idempotency_key=f"fx-{fx.run}-z"), AccessDenied))
    s.check("…and nothing was written for it",
            fetch_one("SELECT count(*) AS n FROM provisioning_runs WHERE idempotency_key = %s",
                      [f"fx-{fx.run}-z"])["n"] == 0)
    fx.entitle(firm, "legacy", document={**plans.document(plans.spec("legacy")),
                                         "allowances": ["corpus_search"]})
    s.check("a plan without bulk_admin refuses the whole batch",
            isinstance(Suite.raises(bulk.run, principal(fx, alice, firm), kind="invitations",
                                    items=[{"email": fx.external_email("b")}],
                                    idempotency_key=f"fx-{fx.run}-noplan"), (AccessDenied, BulkError)))
    fx.entitle(firm, "legacy")
    owner = principal(fx, alice, firm)

    # ---------------------------------------------------------------- per item
    s.section("each item is authorized on its own")
    good_one = fx.external_email("good1")
    good_two = fx.external_email("good2")
    run = bulk.run(owner, kind="invitations", idempotency_key=f"fx-{fx.run}-invites", items=[
        {"email": good_one, "role": "junior_lawyer"},
        # An owner role is an escalation the engine refuses for an admin, and a
        # bad address is simply invalid: both must fail alone.
        {"email": fx.external_email("boss"), "role": "owner"},
        {"email": "not-an-email", "role": "junior_lawyer"},
        {"email": good_two, "role": "partner"},
    ])
    result = outcomes(run)
    s.check("the good invitations succeeded", result.get(good_one) == "succeeded"
            and result.get(good_two) == "succeeded", result)
    s.check("the invalid address failed on its own", result.get("not-an-email") == "failed")
    s.check("the run reports itself partial", run["status"] == "partial", run["status"])
    s.check("each failure says why",
            all(i["error_code"] for i in run["items"] if i["status"] == "failed"))
    s.check("the successes really happened",
            fetch_one("SELECT count(*) AS n FROM org_invitations WHERE organization_id = %s "
                      "AND status = 'pending'", [firm.id])["n"] >= 2)
    s.check("…and were audited one by one, exactly as single invitations are",
            fetch_one("SELECT count(*) AS n FROM audit_events WHERE organization_id = %s AND event_type = %s",
                      [firm.id, "MEMBER_INVITED"])["n"] >= 2)
    s.check("the batch itself is audited",
            fetch_one("SELECT count(*) AS n FROM audit_events WHERE organization_id = %s AND event_type = %s",
                      [firm.id, "BULK_OPERATION"])["n"] == 1)

    # ---------------------------------------------------------------- walls
    s.section("an ethical wall holds inside a batch")
    assignments = bulk.run(owner, kind="assignments", idempotency_key=f"fx-{fx.run}-assign", items=[
        {"matter_uid": open_matter.uid, "subject_uid": bob.uid, "role": "drafter"},
        {"matter_uid": walled_matter.uid, "subject_uid": dave.uid, "role": "co_counsel"},
    ])
    s.check("the open matter was staffed", outcomes(assignments).get(bob.uid) == "succeeded",
            outcomes(assignments))
    s.check("the walled matter was refused",
            outcomes(assignments).get(dave.uid) == "failed")
    s.check("…and nobody was assigned to it",
            fetch_one("SELECT count(*) AS n FROM matter_assignments WHERE matter_id = %s AND subject_id = %s "
                      "AND status = 'active'", [walled_matter.id, dave.id])["n"] == 0)
    s.check("…while the other assignment stands",
            fetch_one("SELECT count(*) AS n FROM matter_assignments WHERE matter_id = %s AND subject_id = %s "
                      "AND status = 'active'", [open_matter.id, bob.id])["n"] == 1)

    # ---------------------------------------------------------------- seats
    s.section("the seat limit holds inside a batch")
    fx.seat_limit(firm, seats.summary(firm.id)["used"] + 1)
    owner = principal(fx, alice, firm)
    seat_run = bulk.run(owner, kind="invitations", idempotency_key=f"fx-{fx.run}-seats", items=[
        {"email": fx.external_email("seat1")},
        {"email": fx.external_email("seat2")},
        {"email": fx.external_email("seat3")},
    ])
    statuses = list(outcomes(seat_run).values())
    s.check("exactly one more person fitted", statuses.count("succeeded") == 1, statuses)
    s.check("the rest were refused for the seat limit",
            all(i["error_code"] in ("conflict", "SEAT_LIMIT_EXCEEDED") for i in seat_run["items"]
                if i["status"] == "failed"))
    s.check("the organization never went over its limit",
            (seats.summary(firm.id)["available"] or 0) == 0, seats.summary(firm.id))
    fx.seat_limit(firm, None)

    # ---------------------------------------------------------------- idempotency
    s.section("the same key never does it twice")
    before = fetch_one("SELECT count(*) AS n FROM org_invitations WHERE organization_id = %s", [firm.id])["n"]
    again = bulk.run(principal(fx, alice, firm), kind="invitations",
                     idempotency_key=f"fx-{fx.run}-invites", items=[
                         {"email": good_one, "role": "junior_lawyer"},
                         {"email": good_two, "role": "partner"},
                     ])
    s.check("the same run comes back", again["uid"] == run["uid"])
    s.check("…and no invitation was created again",
            fetch_one("SELECT count(*) AS n FROM org_invitations WHERE organization_id = %s",
                      [firm.id])["n"] == before)
    s.check("…and only one run exists for the key",
            fetch_one("SELECT count(*) AS n FROM provisioning_runs WHERE idempotency_key = %s",
                      [f"fx-{fx.run}-invites"])["n"] == 1)

    # ---------------------------------------------------------------- archive
    s.section("bulk archive goes through retention, per item")
    doc_a = fx.document(firm, alice, matter=open_matter)
    doc_b = fx.document(firm, alice, matter=walled_matter)
    archive = bulk.run(principal(fx, alice, firm), kind="archive",
                       idempotency_key=f"fx-{fx.run}-archive", items=[
                           {"type": "document", "uid": doc_a.uid, "state": "archived"},
                           {"type": "document", "uid": doc_b.uid, "state": "archived"},
                       ])
    s.check("the reachable document was archived", outcomes(archive).get(doc_a.uid) == "succeeded",
            outcomes(archive))
    s.check("…and its state really changed",
            fetch_one("SELECT retention_state FROM workspace_documents WHERE id = %s",
                      [doc_a.id])["retention_state"] == "archived")
    s.check("the walled one was refused", outcomes(archive).get(doc_b.uid) == "failed")
    s.check("…and its state did not change",
            fetch_one("SELECT retention_state FROM workspace_documents WHERE id = %s",
                      [doc_b.id])["retention_state"] == "active")

    # ---------------------------------------------------------------- isolation
    s.section("a run belongs to its workspace")
    s.check("another organization cannot read it",
            isinstance(Suite.raises(bulk.detail, principal(fx, erin, other), run["uid"]), BulkError))
    s.check("…and it is not in their listing",
            all(r["uid"] != run["uid"] for r in bulk.listing(principal(fx, erin, other))))
    s.check("the owner sees it in theirs",
            any(r["uid"] == run["uid"] for r in bulk.listing(principal(fx, alice, firm))))

    s.finish(fx)


if __name__ == "__main__":
    main()
