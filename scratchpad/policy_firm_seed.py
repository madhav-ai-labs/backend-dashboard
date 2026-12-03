"""A throwaway firm owned by the dev user, for the policy-screen suite.

    Backend\\.venv\\Scripts\\python.exe Backend\\scratchpad\\policy_firm_seed.py seed
    Backend\\.venv\\Scripts\\python.exe Backend\\scratchpad\\policy_firm_seed.py purge

`settings/policies` is wrapped in `OrganizationOnly`, and `authz/admin.py::_firm`
refuses a Personal context — so the policy screen cannot be exercised against
the default dev workspace, which is `org_type: individual`.

This makes a firm of its own rather than borrowing one that is already in the
database. Saving a policy writes a new version and an audit row, and doing that
to somebody's real firm to make a test pass would leave their history with
entries nobody made.

Run the test backend with **`DEV_ORG_SLUG=<the slug this prints>`** to act inside
it. Not `DEV_ORG_ID`: that variable is in `.env` and `config.py` and is read by
nothing — `services/dev_context.py` resolves the workspace by slug. Setting the
id has no effect at all, silently.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from Backend.db import db_cursor, fetch_all, fetch_one, init_pool  # noqa: E402

NAME = "policy-suite-firm"


def dev_user() -> int:
    from Backend.services.dev_context import get_dev_context

    return int(get_dev_context()["user_id"])


def seed() -> dict:
    from Backend.authz import contexts

    existing = fetch_one(
        "SELECT id, org_uid::text AS uid, slug FROM organizations WHERE name = %s", [NAME])
    if existing:
        return {"organization_id": int(existing["id"]), "uid": existing["uid"],
                "slug": existing["slug"], "created": False}

    org = contexts.create_firm(dev_user(), NAME)
    slug = (fetch_one("SELECT slug FROM organizations WHERE id = %s", [org["id"]]) or {}).get("slug")
    return {"organization_id": int(org["id"]), "uid": org["uid"], "slug": slug, "created": True}


def purge() -> dict:
    rows = fetch_all("SELECT id FROM organizations WHERE name = %s", [NAME])
    ids = [int(r["id"]) for r in rows]
    if not ids:
        return {"removed": 0}
    # Each delete inside its own SAVEPOINT. ⚠️ A plain try/except around a
    # failing statement is not enough in PostgreSQL: the first error aborts the
    # whole transaction and every statement after it is refused with
    # `InFailedSqlTransaction`, so the except block swallows the error and the
    # rest of the purge silently does nothing. That is how this script left a
    # firm behind the first time it ran.
    cleared: list[str] = []
    with db_cursor(commit=True) as cur:
        for table in ("org_policies", "organization_members", "authz_profiles", "authz_roles",
                      "entitlements"):
            cur.execute("SAVEPOINT t")
            try:
                cur.execute(f"DELETE FROM {table} WHERE organization_id = ANY(%s)", [ids])
                cur.execute("RELEASE SAVEPOINT t")
                cleared.append(table)
            except Exception:
                # A table this deployment does not have, or one with no such
                # column. Roll back to the savepoint so the transaction lives.
                cur.execute("ROLLBACK TO SAVEPOINT t")
        cur.execute("DELETE FROM organizations WHERE id = ANY(%s)", [ids])
    return {"removed": len(ids), "cleared": cleared}


if __name__ == "__main__":
    init_pool()
    action = sys.argv[1] if len(sys.argv) > 1 else "seed"
    print(json.dumps(purge() if action == "purge" else seed(), indent=1))
