"""Put existing workspaces on a plan. Dry run unless --apply.

    python Backend/scripts/commercial_backfill.py            # report only
    python Backend/scripts/commercial_backfill.py --apply    # make the changes

The commercial layer is additive, and this is what makes it non-breaking: every
context that predates it is named explicitly rather than left to resolve to a
default nobody chose.

1. **The catalogue** is seeded (idempotent). Prices are placeholders and are
   never overwritten once the platform console has edited them.
2. **Every organization gets an entitlement.** A workspace that predates the
   catalogue is grandfathered — every feature, every allowance, no seat limit —
   under an explicit `legacy_*` plan code, so the grandfather is auditable
   rather than implicit:

       individual  -> legacy_individual
       firm        -> legacy_firm
       platform    -> platform

   `status = 'restricted'` (what `authz_backfill.py` sets for an ambiguous
   individual organization) also becomes `lifecycle_state = 'suspended'`.
3. **The lifecycle mirror** is set from the organization's `status`.
4. **It reports, it does not guess.** The distribution of
   `workspace_matters.status` and `workspace_artifacts.workflow_state` is
   printed, because the authorization engine now freezes the contents of a
   closed or archived matter — that behaviour should be confirmed against real
   data before it is relied on. Seat counts per firm are printed for the same
   reason: a real limit is a commercial decision, so this script sets none.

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

from Backend.authz import entitlements, plans  # noqa: E402
from Backend.db import db_cursor, fetch_all, fetch_one  # noqa: E402

#: Organization type -> the plan code a pre-existing workspace is grandfathered
#: onto. Deliberately not `free`: taking features away from a working workspace
#: is not a migration, it is a regression.
LEGACY_PLAN = {"individual": "legacy_individual", "firm": "legacy_firm", "platform": "platform"}

#: `organizations.status` -> the lifecycle state that mirrors it.
STATUS_LIFECYCLE = {"active": "active", None: "active", "restricted": "suspended",
                    "suspended": "suspended", "archived": "archived", "closed": "terminated"}


def plan() -> dict:
    orgs = fetch_all(
        """
        SELECT o.id, o.name, o.org_type, o.status, o.plan_type, o.plan_code, o.lifecycle_state,
               o.entitlement_version, o.seat_limit,
               (SELECT count(*) FROM organization_members m
                 WHERE m.organization_id = o.id AND m.status IN ('active', 'suspended')
                   AND COALESCE(m.seat_status, 'active') = 'active') AS seats_used,
               (SELECT count(*) FROM org_invitations i
                 WHERE i.organization_id = o.id AND i.status = 'pending' AND i.expires_at > NOW()) AS invites,
               (SELECT count(*) FROM workspace_matters wm WHERE wm.organization_id = o.id) AS matters
        FROM organizations o ORDER BY o.id
        """
    )
    needs_plan, needs_lifecycle, already = [], [], []
    for org in orgs:
        proposed = LEGACY_PLAN.get(org["org_type"], "legacy")
        target_state = STATUS_LIFECYCLE.get(org["status"], "active")
        item = {"organization_id": int(org["id"]), "name": org["name"], "org_type": org["org_type"],
                "status": org["status"], "plan_type": org["plan_type"], "plan_code": org["plan_code"],
                "proposed_plan_code": proposed, "lifecycle_state": org["lifecycle_state"],
                "proposed_lifecycle_state": target_state,
                "seats_used": int(org["seats_used"]) + int(org["invites"]),
                "seat_limit": org["seat_limit"], "matters": int(org["matters"])}
        if int(org["entitlement_version"] or 0) == 0:
            needs_plan.append(item)
        else:
            already.append(item)
        if (org["lifecycle_state"] or "active") != target_state:
            needs_lifecycle.append(item)

    return {
        "catalogue": {"plans": len(plans.PLANS),
                      "seeded": fetch_one("SELECT count(*) AS n FROM plan_catalogue")["n"]},
        "entitlements_to_attach": needs_plan,
        "lifecycle_to_align": needs_lifecycle,
        "already_entitled": already,
        # Reported, never acted on. The engine now freezes a closed or archived
        # matter's contents; this is the data that behaviour will meet.
        "matter_status_distribution": [dict(r) for r in fetch_all(
            "SELECT status, count(*) AS n FROM workspace_matters GROUP BY status ORDER BY n DESC")],
        "artifact_state_distribution": [dict(r) for r in fetch_all(
            "SELECT workflow_state, count(*) AS n FROM workspace_artifacts GROUP BY workflow_state "
            "ORDER BY n DESC")],
        # A seat limit is a commercial decision. The numbers are here so one can
        # be chosen deliberately; the script sets none.
        "seat_report": [{"organization_id": o["organization_id"], "name": o["name"],
                         "seats_in_use": o["seats_used"], "seat_limit": o["seat_limit"]}
                        for o in needs_plan + already if o["org_type"] == "firm"],
        "unprocessed_billing_events": fetch_one(
            "SELECT count(*) AS n FROM billing_events WHERE processed_at IS NULL")["n"],
    }


def apply(report: dict) -> None:
    with db_cursor(commit=True) as cur:
        plans.seed(cur)
        for item in report["entitlements_to_attach"]:
            entitlements.apply(
                cur, item["organization_id"], plan_code=item["proposed_plan_code"],
                source="backfill",
                reason=f"grandfathered from plan_type={item['plan_type']!r} by commercial_backfill",
            )
        for item in report["lifecycle_to_align"]:
            cur.execute(
                "UPDATE organizations SET lifecycle_state = %s, lifecycle_reason = %s, "
                "lifecycle_changed_at = NOW() WHERE id = %s",
                [item["proposed_lifecycle_state"], "aligned with status by commercial_backfill",
                 item["organization_id"]],
            )
    entitlements.clear_cache()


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
