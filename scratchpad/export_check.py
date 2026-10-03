"""Export: exactly what the caller could have opened, and nothing else.

    Backend/.venv/Scripts/python.exe Backend/scratchpad/export_check.py

What is proved:

* an export contains **only what the engine would allow item by item** — an
  intern's export has their assigned matters and nothing else, a walled
  partner's has nothing from the walled matter, and work above someone's
  clearance is absent;
* **cross-organization is impossible**: another workspace's export uid is not
  found, and no row from another organization appears in any export;
* **export survives a restricted workspace** (`read_only` and `frozen`) and a
  **legal hold**, because a billing problem must not cost a customer their data
  and a hold preserves rather than hides;
* the artifact **expires** and its downloads are **counted**, and the audit
  record carries counts, never content;
* the **plan's allowance** gates it, and a plan without `data_export` refuses;
* `GET /account/export` and `POST /exports` **agree**, because they share one
  builder.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import authz_http  # noqa: E402,F401

from Backend.authz import entitlements, plans  # noqa: E402
from Backend.authz.guard import AccessDenied  # noqa: E402
from Backend.authz.principal import clear_cache  # noqa: E402
from Backend.db import db_cursor, fetch_one  # noqa: E402
from Backend.exports import builder, service  # noqa: E402
from Backend.exports.service import ExportError  # noqa: E402
from Backend.retention import holds  # noqa: E402
from authz_fixture import Fixture, Suite  # noqa: E402


def principal(fx, user, org):
    clear_cache()
    entitlements.clear_cache()
    return fx.principal(user, org)


def main() -> None:
    s = Suite("export_check")
    fx = Fixture()
    api = authz_http.Api()

    alice = fx.user("Alice")
    bob = fx.user("Bob")
    dave = fx.user("Dave")
    erin = fx.user("Erin")
    firm = fx.firm("Chambers Export", owner=alice)
    other = fx.firm("Chambers Other", owner=erin)
    fx.member(firm, bob, "junior_lawyer")
    fx.member(firm, dave, "partner")

    assigned = fx.matter(firm, alice, "Assigned matter")
    unassigned = fx.matter(firm, alice, "Unassigned matter")
    walled_matter = fx.matter(firm, alice, "Walled matter")
    fx.assign(firm, assigned, bob, "drafter")
    fx.assign(firm, walled_matter, dave, "co_counsel")
    fx.wall(firm, matter=walled_matter, members=[dave])

    doc_assigned = fx.document(firm, alice, matter=assigned, text="Assigned document body.")
    doc_unassigned = fx.document(firm, alice, matter=unassigned, text="Unassigned document body.")
    doc_secret = fx.document(firm, alice, matter=assigned, classification="highly_restricted",
                             text="Above the junior's clearance.")
    other_doc = fx.document(other, erin, text="Another firm's document.")
    fx.artifact(firm, alice, matter=assigned, content="<p>Draft in the assigned matter</p>")

    # ---------------------------------------------------------------- contents
    s.section("an export is what the caller could have opened")
    owner_doc, owner_counts = builder.build(principal(fx, alice, firm), scope="context")
    s.check("the owner's export has their matters", owner_counts["matters"] >= 2, owner_counts)
    s.check("…and no other organization's document",
            not any(d["document_uid"] == other_doc.uid for d in owner_doc["documents"]))
    s.check("…and no other organization's matter",
            not any(m.get("title", "").startswith("Other") for m in owner_doc["matters"]))

    # A member with no `export.create` gets their OWN things, whatever they ask
    # for: the organization's work belongs to the organization.
    junior_doc, junior_counts = builder.build(principal(fx, bob, firm), scope="context")
    s.check("a member without export.create cannot export the organization",
            junior_doc["scope"] == "own", junior_doc["scope"])
    s.check("…so no matters are included", junior_counts["matters"] == 0, junior_counts)
    s.check("…and no documents", junior_counts["documents"] == 0)

    # Someone who MAY export the organization still only gets what they could
    # open: an administrator staffed on one matter exports that one matter.
    # An owner-role member — the default profile that actually carries the
    # `export` verb — staffed on one matter only. An `admin` would hold the
    # `export.create` capability but no per-feature export verb, so their
    # export is empty: administration is not content access, by design.
    # Someone who may export, staffed on one matter, with a clearance BELOW the
    # most sensitive document — so the export can be checked against all three
    # boundaries at once: the capability, the assignment and the clearance.
    nina = fx.user("Nina")
    fx.member(firm, nina, "junior_lawyer", profile_rules={
        "matter_scope": "assigned", "clearance": "internal",
        "features": {f: ["view", "export", "download"] for f in
                     ("matter", "documents", "evidence", "drafting", "research", "calendar")},
        "capabilities": ["export.create"],
    })
    fx.assign(firm, assigned, nina, "reviewer")
    admin_doc, admin_counts = builder.build(principal(fx, nina, firm), scope="context")
    titles = {m["title"] for m in admin_doc["matters"]}
    s.check("an administrator's export has the matter they are staffed on",
            any("Assigned matter" in t for t in titles), titles)
    s.check("…and not the matter they are not", not any("Unassigned" in t for t in titles), titles)
    uids = {d["document_uid"] for d in admin_doc["documents"]}
    s.check("…its documents", doc_assigned.uid in uids)
    s.check("…not the unassigned matter's", doc_unassigned.uid not in uids)
    s.check("…and not the one above their clearance", doc_secret.uid not in uids)

    walled_doc, _ = builder.build(principal(fx, dave, firm), scope="context")
    s.check("a walled partner's export excludes the walled matter",
            not any("Walled matter" in m["title"] for m in walled_doc["matters"]))

    s.section("documents are metadata, and the audit trail is not included")
    s.check("no file bytes are in the document rows",
            all("extracted_text" not in d and "storage_path" not in d for d in owner_doc["documents"]))
    s.check("the export says so plainly", "Metadata only" in owner_doc["notes"]["documents"])
    s.check("audit records are absent", "audit_events" not in json.dumps(owner_doc))

    # ---------------------------------------------------------------- artifact
    s.section("the durable export")
    export = service.create(principal(fx, alice, firm), scope="context", format="json")
    s.check("it is ready", export["status"] == "ready", export)
    s.check("it reports counts", export["item_counts"]["matters"] >= 2)
    s.check("…a checksum", bool(export["sha256"]))
    s.check("…an expiry", export["expires_at"] is not None)
    s.check("…and a download limit", int(export["max_downloads"]) > 0)
    s.check("the path on disk is never returned", "file_path" not in export)
    s.check("the audit record carries counts, not content",
            _audit_has_counts_only(firm.id, export["uid"]))

    path, filename, counted = service.download(principal(fx, alice, firm), export["uid"])
    s.check("it downloads", path.exists() and filename.endswith(".json"))
    s.check("…and the download is counted", counted["downloads"] == 1)
    s.check("…and audited",
            fetch_one("SELECT count(*) AS n FROM audit_events WHERE organization_id = %s AND event_type = %s",
                      [firm.id, "EXPORT_DOWNLOADED"])["n"] == 1)
    content = json.loads(path.read_text(encoding="utf-8"))
    s.check("the file is the export", content["export_uid"] == export["uid"])
    s.check("…and carries no other organization's work",
            "Another firm's document" not in path.read_text(encoding="utf-8"))

    zipped = service.create(principal(fx, alice, firm), scope="context", format="zip")
    s.check("a zip export is built too", zipped["format"] == "zip" and zipped["status"] == "ready")
    zpath, zname, _ = service.download(principal(fx, alice, firm), zipped["uid"])
    import zipfile

    with zipfile.ZipFile(zpath) as archive:
        names = set(archive.namelist())
    s.check("…with the data and a readable copy", "export.json" in names and "matters.csv" in names, names)
    s.check("…and an explanation of what is in it", "README.txt" in names)

    # ---------------------------------------------------------------- limits
    s.section("the artifact does not live forever")
    with db_cursor(commit=True) as cur:
        cur.execute("UPDATE export_jobs SET downloads = max_downloads WHERE export_uid::text = %s",
                    [export["uid"]])
    s.check("once downloaded its allowed number of times it refuses",
            isinstance(Suite.raises(service.download, principal(fx, alice, firm), export["uid"]), ExportError))
    with db_cursor(commit=True) as cur:
        cur.execute("UPDATE export_jobs SET downloads = 0, expires_at = NOW() - INTERVAL '1 hour' "
                    "WHERE export_uid::text = %s", [export["uid"]])
    expired = Suite.raises(service.download, principal(fx, alice, firm), export["uid"])
    s.check("an expired export refuses", isinstance(expired, ExportError) and expired.code == "expired")
    swept = service.sweep()
    s.check("the sweep removes the file", swept["files_removed"] >= 1, swept)
    s.check("…and the row stays, so the audit trail still resolves it",
            fetch_one("SELECT status, file_path FROM export_jobs WHERE export_uid::text = %s",
                      [export["uid"]])["status"] == "expired")
    s.check("…with no path left on it",
            fetch_one("SELECT file_path FROM export_jobs WHERE export_uid::text = %s",
                      [export["uid"]])["file_path"] is None)

    # ---------------------------------------------------------------- isolation
    s.section("exports are per workspace and per person")
    s.check("another organization cannot fetch it",
            isinstance(Suite.raises(service.detail, principal(fx, erin, other), zipped["uid"]), ExportError))
    s.check("…nor download it",
            isinstance(Suite.raises(service.download, principal(fx, erin, other), zipped["uid"]), ExportError))
    s.check("a member without export.create cannot create one",
            isinstance(Suite.raises(service.create, principal(fx, bob, firm)), (AccessDenied, ExportError)))
    s.check("…and does not see the administrator's exports",
            all(e["uid"] != zipped["uid"] for e in service.listing(principal(fx, bob, firm))))
    s.check("…nor download one by uid",
            isinstance(Suite.raises(service.download, principal(fx, bob, firm), zipped["uid"]), ExportError))

    # ---------------------------------------------------------------- restricted
    s.section("a restricted workspace can still take its data out")
    fx.entitle(firm, "legacy", billing_status="expired")
    restricted = service.create(principal(fx, alice, firm), scope="context")
    s.check("a read-only workspace still exports", restricted["status"] == "ready")
    fx.entitle(firm, "legacy", billing_status="terminated")
    frozen = service.create(principal(fx, alice, firm), scope="context")
    s.check("…and so does a terminated one — Rule 11", frozen["status"] == "ready")
    fx.entitle(firm, "legacy")

    s.section("a legal hold preserves; it does not hide")
    holds.place(principal(fx, alice, firm), title="Preserve the assigned matter",
                matter_uid=assigned.uid, reason="A preservation notice covers this matter.")
    held = service.create(principal(fx, alice, firm), scope="context")
    s.check("held work is still exported", held["item_counts"]["documents"] >= 1, held["item_counts"])

    # ---------------------------------------------------------------- allowance
    s.section("the plan decides whether export exists at all")
    fx.entitle(firm, "legacy", document={**plans.document(plans.spec("legacy")),
                                         "allowances": ["corpus_search"]})
    refused = Suite.raises(service.create, principal(fx, alice, firm), scope="context")
    s.check("a plan without data_export refuses", isinstance(refused, (AccessDenied, ExportError)),
            type(refused).__name__)
    fx.entitle(firm, "legacy", document={**plans.document(plans.spec("legacy")),
                                         "limits": {"exports_per_month": 1}})
    clear_cache()
    entitlements.clear_cache()
    quota_refused = Suite.raises(service.create, principal(fx, alice, firm), scope="context")
    s.check("…and a monthly allowance that is used up refuses with a quota message",
            isinstance(quota_refused, ExportError) and quota_refused.code == "quota",
            getattr(quota_refused, "code", quota_refused))
    fx.entitle(firm, "legacy")

    # ---------------------------------------------------------------- agreement
    s.section("the account export and the workspace export agree")
    account_client = api.as_user(alice, firm)
    account = authz_http.body(account_client.get("/account/export"))
    fresh, counts = builder.build(principal(fx, alice, firm), scope="context")
    s.check("the account export is permission-correct too",
            len(account["matters"]) == counts["matters"], (len(account["matters"]), counts["matters"]))
    s.check("…and its documents match the builder's",
            {d["document_uid"] for d in account["documents"]} ==
            {d["document_uid"] for d in fresh["documents"]})
    s.check("…and it is audited as an export",
            fetch_one("SELECT count(*) AS n FROM audit_events WHERE organization_id = %s AND event_type = %s",
                      [firm.id, "EXPORT_CREATED"])["n"] >= 2)

    s.finish(fx)


def _audit_has_counts_only(org_id: int, uid: str) -> bool:
    # `change(new=...)` lands in `new_state`, not `metadata`.
    row = fetch_one("SELECT metadata, new_state FROM audit_events WHERE organization_id = %s "
                    "AND resource_id = %s AND event_type = 'EXPORT_CREATED' ORDER BY id DESC LIMIT 1",
                    [org_id, uid])
    if row is None:
        return False
    text = json.dumps({"metadata": row["metadata"], "new_state": row["new_state"]}, default=str)
    return "counts" in text and "Assigned document body" not in text


if __name__ == "__main__":
    main()
