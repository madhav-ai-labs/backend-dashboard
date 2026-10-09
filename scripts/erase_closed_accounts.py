"""Finish deleting accounts that were closed before closing meant deleting.

    python Backend/scripts/erase_closed_accounts.py            # dry run: who, and what they still have
    python Backend/scripts/erase_closed_accounts.py --apply    # erase them

Closing an account used to set `status = 'deleted'` and end its sessions. The
person was told the account was deleted; their Personal workspace, profile,
password hash and sign-in history were all kept. Accounts closed that way are
still in that state. This finds them and runs the real removal
(`account/deletion.erase_now`): the same walk a deleted account gets today,
with no grace period, because these people already asked and were already told.

A legal hold still stops it, and so does being the only owner of a firm; each
is reported and left exactly as it is. Without `--apply` nothing is changed.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from Backend.account import deletion  # noqa: E402
from Backend.db import fetch_all, fetch_one, init_pool  # noqa: E402
from Backend.retention import service as retention  # noqa: E402


def closed_not_erased() -> list[dict]:
    return [dict(r) for r in fetch_all(
        """
        SELECT u.id, u.user_uid::text AS uid, u.email, u.updated_at,
               (SELECT o.id FROM organizations o WHERE o.org_type = 'individual' AND o.owner_user_id = u.id) AS org
        FROM app_users u
        WHERE u.status = 'deleted' AND u.email NOT LIKE 'deleted-%%@deleted.invalid'
          AND NOT EXISTS (SELECT 1 FROM account_deletions d WHERE d.user_id = u.id AND d.state = 'scheduled')
        ORDER BY u.id
        """)]


def holdings(row: dict) -> str:
    parts = []
    if row["org"] is not None:
        for label, kind in (("matters", "matter"), ("documents", "document"), ("drafts", "artifact")):
            table = retention.TABLES[kind][0]
            n = fetch_one(f"SELECT count(*) AS n FROM {table} WHERE organization_id = %s "
                          "AND retention_state <> 'deleted'", [row["org"]])["n"]
            if n:
                parts.append(f"{n} {label}")
    for label, table in (("a password", "user_credentials"), ("a profile", "user_profiles")):
        if fetch_one(f"SELECT 1 AS x FROM {table} WHERE user_id = %s", [row["id"]]):
            parts.append(label)
    return ", ".join(parts) or "only the account row"


def main() -> int:
    parser = argparse.ArgumentParser(description="Erase accounts that were closed but never removed.")
    parser.add_argument("--apply", action="store_true", help="erase them (default: only report)")
    args = parser.parse_args()
    init_pool()
    rows = closed_not_erased()
    if not rows:
        print("No closed account is waiting to be erased.")
        return 0
    print(f"{len(rows)} account(s) were closed and never removed:")
    failed = 0
    for row in rows:
        print(f"  {row['email']:<44} closed {row['updated_at']:%Y-%m-%d}; still holds {holdings(row)}")
        if not args.apply:
            continue
        try:
            outcome = deletion.erase_now(int(row["id"]), reason="closed before deletion was implemented")
        except Exception as exc:  # noqa: BLE001
            print(f"      could not be erased: {type(exc).__name__}")
            failed += 1
            continue
        if outcome["state"] == "completed":
            print("      erased.")
        else:
            failed += 1
            print(f"      not finished: {outcome.get('waiting_on') or outcome.get('error') or outcome['state']}")
    if not args.apply:
        print("\nNothing was changed. Run again with --apply to erase them.")
        return 0
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
