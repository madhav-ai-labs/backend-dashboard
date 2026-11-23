"""Seed the notification feed from activity that already happened.

Producers only fire on new writes, so a workspace that has been in use for
months would show an empty bell until the next upload. This walks the existing
`workspace_events` and `workspace_documents` and writes the notifications those
would have produced.

Safe to run repeatedly: `notify()` dedupes on (entity_type, entity_uid, type),
so a second run adds nothing.

    python Backend/scripts/backfill_notifications.py [--limit 50] [--dry-run]
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from Backend.db import fetch_all, init_pool  # noqa: E402
from Backend.notifications import producers  # noqa: E402
from Backend.notifications.service import count_items  # noqa: E402
from Backend.auth.context import run_as_system  # noqa: E402
from Backend.services.dev_context import get_dev_context  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--limit", type=int, default=50, help="How many of each kind to walk back over")
    parser.add_argument("--dry-run", action="store_true", help="Report what would be written and stop")
    args = parser.parse_args()

    init_pool()

    # `notify()` and `count_items()` both ask for the current identity. A script
    # has no request, so without this they raise NotAuthenticated the moment
    # authentication is enabled -- and notify() used to swallow that, which made
    # this script report success while writing nothing.
    with run_as_system():
        return _run(args)


def _run(args) -> int:
    ctx = get_dev_context()
    org_id = ctx["organization_id"]

    events = fetch_all(
        """
        SELECT e.event_uid::text AS event_uid, e.title, e.event_type, e.starts_at,
               m.title AS matter_title
        FROM workspace_events e
        LEFT JOIN workspace_matters m ON m.id = e.matter_id
        WHERE e.organization_id = %s
        ORDER BY e.starts_at DESC
        LIMIT %s
        """,
        [org_id, args.limit],
    )
    documents = fetch_all(
        """
        SELECT document_uid::text AS document_uid, title, file_name, document_type
        FROM workspace_documents
        WHERE organization_id = %s AND COALESCE(is_deleted, FALSE) = FALSE
        ORDER BY created_at DESC
        LIMIT %s
        """,
        [org_id, args.limit],
    )

    print("Found " + str(len(events)) + " events and " + str(len(documents)) + " documents.")
    if args.dry_run:
        print("Dry run, nothing written.")
        return 0

    # `count_items` returns (count, exact); past its scan ceiling the figure is
    # a floor, and a backfill report that quietly subtracts two floors would
    # claim a "new" number that is neither.
    before, before_exact = count_items("all")
    for event in events:
        producers.event_created(event)
    for document in documents:
        producers.document_uploaded(document)
    after, after_exact = count_items("all")

    note = "" if before_exact and after_exact else "  (at least; the count stopped at its ceiling)"
    print("Notifications: " + str(before) + " -> " + str(after)
          + " (" + str(after - before) + " new)" + note)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
