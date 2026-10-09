"""Confirm an account's email address from the command line.

    python Backend/scripts/verify_email.py --email someone@example.com            # what is its state?
    python Backend/scripts/verify_email.py --email someone@example.com --apply    # mark it confirmed
    python Backend/scripts/verify_email.py --unconfirmed                          # who is waiting

A new account can do nothing until it returns the code mailed to its address.
With no mail server configured (local development) that code is queued and
never arrives, so a person who registers is stuck at the door. This is the way
in for an operator who knows the address is the person's: it records the
address as confirmed, by hand, and says so in the audit stream.

It does not read or print the code — codes are stored hashed — and it does
not weaken the check for anyone else. Without `--apply` it changes nothing.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from Backend.auth import email_verification  # noqa: E402
from Backend.db import db_cursor, fetch_all, fetch_one, init_pool  # noqa: E402


def unconfirmed() -> int:
    rows = fetch_all(
        """
        SELECT u.email, u.created_at, v.last_sent_at, v.attempts
        FROM app_users u JOIN email_verifications v ON v.user_id = u.id
        WHERE u.status <> 'deleted' AND v.purpose = 'registration' AND v.verified_at IS NULL
        ORDER BY u.created_at
        """)
    if not rows:
        print("No account is waiting on a confirmation code.")
        return 0
    print(f"{len(rows)} account(s) waiting on a confirmation code:")
    for r in rows:
        print(f"  {r['email']:<44} registered {r['created_at']:%Y-%m-%d %H:%M}, "
              f"last code sent {r['last_sent_at']:%Y-%m-%d %H:%M}" if r["last_sent_at"] else f"  {r['email']}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Confirm an account's email address by hand.")
    parser.add_argument("--email", help="the account's address")
    parser.add_argument("--unconfirmed", action="store_true", help="list accounts waiting on a code")
    parser.add_argument("--apply", action="store_true", help="record the address as confirmed (default: only report)")
    args = parser.parse_args()
    init_pool()
    if args.unconfirmed:
        return unconfirmed()
    if not args.email:
        parser.error("give --email, or --unconfirmed to list who is waiting")

    user = fetch_one("SELECT id, email, status FROM app_users WHERE lower(email) = lower(%s)", [args.email.strip()])
    if user is None or user["status"] == "deleted":
        print(f"No account for {args.email}.")
        return 1
    state = email_verification.status(int(user["id"]))
    waiting = fetch_one("SELECT 1 AS x FROM email_verifications WHERE user_id = %s AND purpose = 'registration' "
                        "AND verified_at IS NULL", [user["id"]]) is not None
    print(f"{user['email']}")
    print(f"  address confirmed:        {'yes' if state['email_verified'] else 'no'}")
    print(f"  waiting on a code:        {'yes' if waiting else 'no'}")
    if state["pending_email"]:
        print(f"  new address not yet confirmed: {state['pending_email']} (left as it is)")
    if state["email_verified"]:
        print("Nothing to do.")
        return 0
    if not args.apply:
        print("Nothing was changed. Run again with --apply to record this address as confirmed.")
        return 0
    with db_cursor(commit=True) as cur:
        email_verification.mark_verified(cur, int(user["id"]), user["email"], via="operator")
    print("Recorded as confirmed (by an operator). The account can sign in and work now.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
