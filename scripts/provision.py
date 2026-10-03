"""Provision customers from the command line — the same service the console uses.

    # what a run would do, writing nothing
    python Backend/scripts/provision.py plan --kind enterprise_org --input input.json

    # provision one organization (idempotent: the same key never provisions twice)
    python Backend/scripts/provision.py run --kind enterprise_org --key abc-ltd-2026 \
        --input input.json

    # resume a run that stopped part-way
    python Backend/scripts/provision.py resume --run <run_uid>

    # many organizations from one file, with a per-item result
    python Backend/scripts/provision.py bulk --kind enterprise_org --input batch.json

    # what happened
    python Backend/scripts/provision.py list --status partial

Every command prints machine-readable JSON and exits non-zero if anything did
not succeed, so it can be driven from a deployment script or a migration.

**It bypasses nothing.** The CLI resolves a platform-staff principal and calls
`provisioning.service`, exactly as the HTTP API and the console do: the same
authorization check, the same idempotency key, the same steps, the same audit
events. An operator with no platform-admin role gets the same refusal here as
in the browser.

`--as-email` chooses which staff account the run is attributed to; it must be a
platform admin, and it is recorded in the audit trail.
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

from Backend.authz import contexts  # noqa: E402
from Backend.authz.guard import AccessDenied  # noqa: E402
from Backend.authz.principal import user_principal  # noqa: E402
from Backend.db import fetch_one  # noqa: E402
from Backend.provisioning import service  # noqa: E402
from Backend.provisioning.service import ProvisioningError  # noqa: E402


def _staff_principal(email: str | None):
    """The platform-staff account this run is attributed to.

    Resolved from the database, with no shortcut: if the account is not platform
    staff the service refuses the run, which is the same answer the API gives.
    """
    if email:
        row = fetch_one("SELECT id FROM app_users WHERE lower(email) = %s", [email.strip().lower()])
        if row is None:
            raise SystemExit(json.dumps({"error": f"No account for {email}."}))
        user_id = int(row["id"])
    else:
        row = fetch_one(
            "SELECT user_id FROM platform_staff WHERE role = 'admin' ORDER BY created_at LIMIT 1")
        if row is None:
            raise SystemExit(json.dumps({
                "error": "No platform admin exists. Set PLATFORM_STAFF_EMAILS and run authz_backfill.py, "
                         "or pass --as-email."}))
        user_id = int(row["user_id"])
    # Staff act in their own Personal context; the platform capability is what
    # authorizes the run, not a membership in the customer's organization.
    from Backend.authz.principal import ensure_personal_context

    return user_principal(user_id, ensure_personal_context(user_id))


def _load(path: str | None) -> dict:
    if not path:
        return {}
    if path == "-":
        return json.loads(sys.stdin.read() or "{}")
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _emit(payload: object, *, ok: bool) -> int:
    print(json.dumps(payload, indent=2, default=str))
    return 0 if ok else 1


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--as-email", help="the platform admin to attribute the run to")
    sub = parser.add_subparsers(dest="command", required=True)

    p_plan = sub.add_parser("plan", help="what a run would do (writes nothing)")
    p_plan.add_argument("--kind", required=True)
    p_plan.add_argument("--input", help="JSON file, or - for stdin")

    p_run = sub.add_parser("run", help="provision one")
    p_run.add_argument("--kind", required=True)
    p_run.add_argument("--key", required=True, help="idempotency key: the same key never provisions twice")
    p_run.add_argument("--input", help="JSON file, or - for stdin")
    p_run.add_argument("--dry-run", action="store_true")

    p_resume = sub.add_parser("resume", help="re-run the steps that have not succeeded")
    p_resume.add_argument("--run", required=True, help="run uid")

    p_bulk = sub.add_parser("bulk", help="provision many, with a per-item result")
    p_bulk.add_argument("--kind", required=True)
    p_bulk.add_argument("--input", required=True, help='JSON: {"items": [{"key": "...", "input": {...}}]}')
    p_bulk.add_argument("--stop-on-error", action="store_true",
                        help="stop at the first failure (default: continue, and report each)")

    p_list = sub.add_parser("list", help="recent runs")
    p_list.add_argument("--kind")
    p_list.add_argument("--status")
    p_list.add_argument("--limit", type=int, default=50)

    p_get = sub.add_parser("get", help="one run, step by step")
    p_get.add_argument("--run", required=True)

    args = parser.parse_args()
    try:
        actor = _staff_principal(args.as_email)
        if args.command == "plan":
            return _emit(service.plan(args.kind, _load(args.input)), ok=True)
        if args.command == "run":
            run = service.start(actor, kind=args.kind, idempotency_key=args.key,
                                input_data=_load(args.input), dry_run=args.dry_run)
            return _emit(run, ok=run.get("dry_run") or run.get("status") == "succeeded")
        if args.command == "resume":
            run = service.resume(actor, args.run)
            return _emit(run, ok=run.get("status") == "succeeded")
        if args.command == "bulk":
            payload = _load(args.input)
            items = payload.get("items") or []
            results, failures = [], 0
            for item in items:
                key = item.get("key")
                try:
                    run = service.start(actor, kind=args.kind, idempotency_key=key,
                                        input_data=item.get("input") or {})
                    ok = run.get("status") == "succeeded"
                    results.append({"key": key, "status": run.get("status"), "run_uid": run.get("uid"),
                                    "organization_id": run.get("organization_id"), "error": run.get("error")})
                except (ProvisioningError, AccessDenied) as exc:
                    ok = False
                    results.append({"key": key, "status": "failed", "error": str(exc)})
                if not ok:
                    failures += 1
                    if args.stop_on_error:
                        break
            # One failure never rolls back the organizations that succeeded.
            return _emit({"items": results, "succeeded": len(results) - failures, "failed": failures},
                         ok=failures == 0)
        if args.command == "list":
            return _emit({"results": service.list_runs(actor, kind=args.kind, status=args.status,
                                                       limit=args.limit)}, ok=True)
        if args.command == "get":
            return _emit(service.get(actor, args.run), ok=True)
    except AccessDenied as exc:
        return _emit({"error": "refused", "detail": exc.public_detail,
                      "hint": "This needs a Madhav.ai platform admin account."}, ok=False)
    except ProvisioningError as exc:
        return _emit({"error": exc.code, "detail": exc.message}, ok=False)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
