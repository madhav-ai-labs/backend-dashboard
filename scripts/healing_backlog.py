"""Queue, inspect and requeue the metadata-healing backlog.

The ingestion pipeline flagged 99,706 review items across 40,603 cases in
`human_review_queue`. This turns them into durable `metadata.heal_backlog` jobs
(P3) through the Request Manager — one per case, at that case's current source
version — for the orchestration AI pool to work through on model capacity nobody
else is using.

This script only ever WRITES THE QUEUE. It never calls the model and never runs a
check itself: processing belongs to the AI pool inside the API process, because
that is where the model scheduler lives, and a second process calling Ollama on
its own would be exactly the competition the scheduler exists to prevent. The API
process's outbox relay picks the jobs up.

Order: cases whose flagged issue is on a field v1 heals (title, parties, date)
first, high-priority items before normal ones, then the rest.

Resumable and idempotent: a case that already has a healing job is skipped, and
the job's per-version `dedupe_key` makes a double enqueue a no-op anyway. Each case commits
on its own, so an interrupted run loses nothing.

    python Backend/scripts/healing_backlog.py enqueue                 # dry run
    python Backend/scripts/healing_backlog.py enqueue --apply
    python Backend/scripts/healing_backlog.py enqueue --apply --limit 500
    python Backend/scripts/healing_backlog.py status
    python Backend/scripts/healing_backlog.py requeue --status permanently_failed          # dry run
    python Backend/scripts/healing_backlog.py requeue --status permanently_failed --apply
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from Backend.db import fetch_all, fetch_one, init_pool  # noqa: E402
from Backend.llm.scheduler import P3  # noqa: E402

#: How `human_review_queue.field_name` spells the fields v1 heals.
HEALABLE_REVIEW_FIELDS = ("title", "petitioners", "respondents", "decision_date")

_BACKLOG_SQL = """
    SELECT c.case_uid, q.case_id,
           -- COALESCE: bool_or over only-NULL field names is NULL, and NULL sorts
           -- FIRST under DESC — which put unflagged cases ahead of title issues.
           COALESCE(bool_or(q.field_name = ANY(%(healable)s)), false) AS healable_issue,
           COALESCE(bool_or(q.field_name IN ('title', 'petitioners', 'respondents')), false) AS identity_issue,
           COALESCE(bool_or(q.priority = 'high'), false) AS high_priority,
           count(*) AS issues
    FROM human_review_queue q
    JOIN legal_cases c ON c.id = q.case_id
    WHERE q.status = 'pending'
      AND NOT EXISTS (
          SELECT 1 FROM orch_jobs j WHERE j.case_uid = c.case_uid AND j.operation LIKE 'metadata.%%'
      )
    GROUP BY q.case_id, c.case_uid
    HAVING %(scope_all)s OR COALESCE(bool_or(q.field_name = ANY(%(healable)s)), false)
    ORDER BY identity_issue DESC, healable_issue DESC, high_priority DESC, issues DESC, q.case_id
    LIMIT %(limit)s
"""


def cmd_enqueue(args: argparse.Namespace) -> int:
    from Backend.healing.queue import enqueue_heal
    from Backend.research.source_version import current_source_version

    params = {
        "healable": list(HEALABLE_REVIEW_FIELDS),
        "scope_all": args.scope == "all",
        "limit": args.limit or 10_000_000,
    }
    rows = fetch_all(_BACKLOG_SQL, params)
    identity = sum(1 for r in rows if r["identity_issue"])
    healable = sum(1 for r in rows if r["healable_issue"])
    print(f"\n{len(rows):,} cases to queue (scope: {args.scope})")
    print(f"  {identity:,} with a flagged title or party issue  — queued first")
    print(f"  {healable - identity:,} with a flagged date issue")
    print(f"  {len(rows) - healable:,} flagged on other fields (their six v1 fields are still verified)")
    already = fetch_one("SELECT count(DISTINCT case_uid) AS n FROM orch_jobs WHERE operation LIKE %s", ["metadata.%"])["n"]
    print(f"  {already:,} healing jobs already exist and are skipped")

    for r in rows[:5]:
        print(f"    {r['case_uid'][:12]}…  issues={r['issues']}  identity={r['identity_issue']}  high={r['high_priority']}")

    if not args.apply:
        print("\nDRY RUN — nothing was queued. Re-run with --apply.")
        print("Recording each case's source version takes a few milliseconds per case;"
              " a full run is minutes, and it is safe to interrupt.")
        return 0

    started, queued, missing = time.monotonic(), 0, 0
    try:
        for i, r in enumerate(rows, start=1):
            source = current_source_version(r["case_uid"])
            if source is None:
                missing += 1
                continue
            if enqueue_heal(r["case_uid"], source, priority=P3, reason="backlog"):
                queued += 1
            if i % args.progress == 0:
                rate = i / max(time.monotonic() - started, 1e-6)
                print(f"  {i:,}/{len(rows):,} examined · {queued:,} queued · {rate:,.0f} cases/s")
    except KeyboardInterrupt:
        print("\nInterrupted. Everything queued so far is kept; run again to continue.")
    print(f"\n{queued:,} jobs queued at P3 ({missing} cases no longer exist). The worker drains them"
          " when the model is idle.")
    return 0


def cmd_status(_: argparse.Namespace) -> int:
    from Backend.healing.queue import stats

    print(json.dumps(stats(), indent=2, default=str))
    return 0


def cmd_requeue(args: argparse.Namespace) -> int:
    from Backend.healing.queue import requeue, stats

    count = stats()["by_status"].get(args.status, 0)
    print(f"{count:,} jobs are {args.status}.")
    if not args.apply:
        print("DRY RUN — nothing was requeued. Re-run with --apply.")
        return 0
    rows = requeue(status=args.status, limit=args.limit or 10_000_000)
    print(f"{len(rows):,} jobs requeued with their attempts reset.")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)

    enqueue = sub.add_parser("enqueue", help="Queue the flagged ingestion-review cases")
    enqueue.add_argument("--apply", action="store_true", help="Actually queue. Without it this only reports.")
    enqueue.add_argument("--limit", type=int, default=0, help="Stop after N cases (0 = all)")
    enqueue.add_argument("--scope", choices=("all", "healable"), default="all",
                         help="all flagged cases, or only those flagged on a field v1 heals")
    enqueue.add_argument("--progress", type=int, default=500)
    enqueue.set_defaults(func=cmd_enqueue)

    status = sub.add_parser("status", help="Queue progress")
    status.set_defaults(func=cmd_status)

    rq = sub.add_parser("requeue", help="Put finished or failed jobs back in the queue")
    rq.add_argument("--status", required=True, choices=("permanently_failed", "retryable", "completed", "skipped"))
    rq.add_argument("--apply", action="store_true")
    rq.add_argument("--limit", type=int, default=0)
    rq.set_defaults(func=cmd_requeue)

    args = parser.parse_args()
    init_pool()
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
