"""What publishing a notice would do, before you do it.

    Backend\\.venv\\Scripts\\python.exe Backend\\scripts\\policy_status.py

Read-only. Takes no `--apply` because there is nothing here to apply.

## Why this exists

Publishing a notice is four edits to one Markdown file, and the fourth of them
prompts **every account in the deployment** at once: `requires_acceptance` is
true by default, acceptance is recorded per version, so the moment a version
goes live it is pending for everybody who has not accepted that exact text.
`PolicyBanner` then shows on every screen until each person accepts.

That is correct behaviour and it is the point of the mechanism. It is also a
user-visible event across the whole product, caused by editing a file that
looks like documentation. This prints the number first, so publishing is timed
rather than discovered.

It also reports the privacy contact, because a notice that tells people how to
reach you is no use if `PRIVACY_CONTACT_EMAIL` is unset — the API serves that
field and it is empty by default.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from Backend.config import get_settings  # noqa: E402
from Backend.db import fetch_all, fetch_one, init_pool  # noqa: E402
from Backend.policies import service as notices  # noqa: E402


def accounts() -> dict[str, int]:
    row = fetch_one(
        """
        SELECT count(*) FILTER (WHERE status = 'active')  AS active,
               count(*)                                   AS total
          FROM app_users
        """) or {}
    return {"active": int(row.get("active") or 0), "total": int(row.get("total") or 0)}


def accepted_counts(key: str) -> dict[str, int]:
    """How many active accounts accepted each version of this notice."""
    rows = fetch_all(
        """
        SELECT a.version, count(DISTINCT a.user_id) AS n
          FROM policy_acceptances a
          JOIN app_users u ON u.id = a.user_id AND u.status = 'active'
         WHERE a.policy_key = %s
         GROUP BY a.version
         ORDER BY a.version
        """,
        [key])
    return {r["version"]: int(r["n"]) for r in rows}


def main() -> None:
    init_pool()
    people = accounts()
    contact = get_settings().privacy_contact_email

    print("Notices")
    print("=" * 72)
    print(f"Active accounts: {people['active']}  (of {people['total']} rows in app_users)")
    print(f"PRIVACY_CONTACT_EMAIL: {contact or 'NOT SET -- /policies serves no contact'}")
    print()

    catalogue = notices.catalogue()
    if not catalogue:
        print("No notice files found under compliance/policies/.")
        return

    for policy in catalogue:
        key = policy["key"]
        counts = accepted_counts(key)
        state = "PUBLISHED" if policy["published"] else "not published"
        print(f"{policy['title']}  [{key}]")
        print(f"  state            {state}")
        print(f"  version          {policy['version'] or '(none)'}")
        print(f"  effective_from   {policy['effective_from'] or '(none)'}")
        print(f"  needs acceptance {policy['requires_acceptance']}")
        print(f"  body             {len(policy['body'])} characters")

        if not policy["published"]:
            # Why it is not published, in the parser's own terms, so the fix is
            # obvious rather than a guess.
            missing = []
            if not policy["version"]:
                missing.append("no version")
            if not policy["body"]:
                missing.append("no body")
            if missing:
                print(f"  blocked by       {', '.join(missing)}")
            else:
                print("  blocked by       published: false (the text is there and the header says no)")

        if policy["requires_acceptance"]:
            if policy["published"]:
                have = counts.get(policy["version"], 0)
                print(f"  accepted         {have} of {people['active']} active accounts, "
                      f"this version")
                print(f"  >> PROMPTED NOW  {max(people['active'] - have, 0)} accounts see the banner")
            else:
                print(f"  >> IF PUBLISHED  {people['active']} accounts would be prompted at once")
                if counts:
                    print("                   they have accepted an earlier version, so the "
                          "banner will say \"updated\"")
                else:
                    print("                   none has seen any version, so the banner will say "
                          "\"please read and accept\"")
        else:
            print("  >> nobody is prompted: requires_acceptance is false")

        if counts:
            older = ", ".join(f"{v}: {n}" for v, n in counts.items())
            print(f"  acceptance log   {older}")
        print()

    print("Publishing: see compliance/policies/README.md. Four edits to one file, and the")
    print("fourth one is the banner above. compliance_check.py permits a complete notice and")
    print("refuses an incomplete one, so run it after.")


if __name__ == "__main__":
    main()
