"""Bring existing data under the authorization model. Dry run unless --apply.

    python Backend/scripts/authz_backfill.py            # report only
    python Backend/scripts/authz_backfill.py --apply    # make the changes

Conservative by design — it never guesses:

1. Personal contexts. An `individual` organization with no owner whose only
   member is a single owner becomes that user's Personal context
   (`owner_user_id`). Nothing moves. Any other individual organization (no
   members, several members, or its owner already has a Personal context) is
   REPORTED and set `status = 'restricted'`, so nobody works in it until a
   person decides.
2. Firms. Every `firm` organization gets the default profiles, roles and
   policy if it has none, and each membership gets the role matching its
   legacy `role` text (owner/admin; everyone else junior_lawyer — the
   narrowest working profile). Firm matters with no responsible person are
   REPORTED (an owner staffs them); nothing is assigned by guess.
3. Resources. Documents whose `document_type` is evidence by nature get
   `feature = 'evidence'`. Classification stays at the column default
   (`internal`) — the organization reclassifies.
4. Platform. The platform context exists, and PLATFORM_STAFF_EMAILS are staff.

Idempotent: a second run reports nothing left to do.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

_BACKEND_DIR = Path(__file__).resolve().parents[1]
_PROJECT_ROOT = _BACKEND_DIR.parent
for candidate in (_PROJECT_ROOT, _BACKEND_DIR):
    if str(candidate) not in sys.path:
        sys.path.insert(0, str(candidate))

from Backend.authz import contexts, registry  # noqa: E402
from Backend.authz.principal import bump_versions  # noqa: E402
from Backend.config import get_settings  # noqa: E402
from Backend.db import db_cursor, fetch_all  # noqa: E402


def plan() -> dict:
    report: dict = {"personal_adopt": [], "individual_restrict": [], "firm_seed": [], "membership_roles": [],
                    "unstaffed_matters": [], "evidence_documents": 0}
    individuals = fetch_all(
        """
        SELECT o.id, o.name, o.status,
               (SELECT array_agg(m.user_id ORDER BY m.user_id) FROM organization_members m
                WHERE m.organization_id = o.id) AS members,
               (SELECT array_agg(m.role ORDER BY m.user_id) FROM organization_members m
                WHERE m.organization_id = o.id) AS roles
        FROM organizations o
        WHERE o.org_type = 'individual' AND o.owner_user_id IS NULL
        """
    )
    owners_with_personal = {int(r["owner_user_id"]) for r in fetch_all(
        "SELECT owner_user_id FROM organizations WHERE org_type = 'individual' AND owner_user_id IS NOT NULL")}
    for org in individuals:
        members = org["members"] or []
        if len(members) == 1 and (org["roles"] or [None])[0] == "owner" and members[0] not in owners_with_personal:
            report["personal_adopt"].append({"organization_id": org["id"], "name": org["name"],
                                             "owner_user_id": members[0]})
            owners_with_personal.add(members[0])
        elif org["status"] != "restricted":
            report["individual_restrict"].append({"organization_id": org["id"], "name": org["name"],
                                                  "members": members,
                                                  "why": "not exactly one owner, or the owner already has a "
                                                         "Personal context"})
    for firm in fetch_all("SELECT id, name FROM organizations WHERE org_type = 'firm'"):
        has_roles = fetch_all("SELECT 1 FROM authz_roles WHERE organization_id = %s LIMIT 1", [firm["id"]])
        if not has_roles:
            report["firm_seed"].append({"organization_id": firm["id"], "name": firm["name"]})
        for m in fetch_all("SELECT user_id, role FROM organization_members WHERE organization_id = %s "
                           "AND role_id IS NULL", [firm["id"]]):
            key = m["role"] if m["role"] in ("owner", "admin") else "junior_lawyer"
            report["membership_roles"].append({"organization_id": firm["id"], "user_id": m["user_id"],
                                               "legacy_role": m["role"], "role": key})
        for matter in fetch_all(
            """
            SELECT mt.matter_uid::text AS uid, mt.title FROM workspace_matters mt
            WHERE mt.organization_id = %s AND NOT EXISTS (
                SELECT 1 FROM matter_assignments a WHERE a.matter_id = mt.id AND a.status = 'active'
                  AND a.assignment_role = 'responsible')
            """,
            [firm["id"]],
        ):
            report["unstaffed_matters"].append({"organization_id": firm["id"], **matter})
    report["evidence_documents"] = fetch_all(
        "SELECT count(*) AS n FROM workspace_documents WHERE feature = 'documents' AND document_type = ANY(%s)",
        [sorted(registry.EVIDENCE_DOCUMENT_TYPES)])[0]["n"]
    return report


def apply(report: dict) -> None:
    contexts.platform_context_id()
    emails = [e.strip() for e in get_settings().platform_staff_emails.split(",") if e.strip()]
    if emails:
        contexts.bootstrap_platform_staff(emails)
    with db_cursor(commit=True) as cur:
        for item in report["personal_adopt"]:
            cur.execute("UPDATE organizations SET owner_user_id = %s WHERE id = %s AND owner_user_id IS NULL",
                        [item["owner_user_id"], item["organization_id"]])
            bump_versions(cur, f"user:{item['owner_user_id']}", f"org:{item['organization_id']}")
        for item in report["individual_restrict"]:
            cur.execute("UPDATE organizations SET status = 'restricted' WHERE id = %s", [item["organization_id"]])
            bump_versions(cur, f"org:{item['organization_id']}")
        for item in report["firm_seed"]:
            contexts.seed_firm(cur, item["organization_id"], actor_id=None)
        for item in report["membership_roles"]:
            cur.execute("SELECT id FROM authz_roles WHERE organization_id = %s AND key = %s",
                        [item["organization_id"], item["role"]])
            role = cur.fetchone()
            if role:
                cur.execute("UPDATE organization_members SET role_id = %s WHERE organization_id = %s "
                            "AND user_id = %s AND role_id IS NULL",
                            [role["id"], item["organization_id"], item["user_id"]])
                bump_versions(cur, f"org:{item['organization_id']}", f"user:{item['user_id']}")
        cur.execute("UPDATE workspace_documents SET feature = 'evidence' "
                    "WHERE feature = 'documents' AND document_type = ANY(%s)",
                    [sorted(registry.EVIDENCE_DOCUMENT_TYPES)])


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--apply", action="store_true", help="make the changes (default: report only)")
    args = parser.parse_args()
    report = plan()
    print(json.dumps(report, indent=2, default=str))
    if not args.apply:
        print("\nDry run. Re-run with --apply to make these changes.")
        return 0
    apply(report)
    print("\nApplied.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
