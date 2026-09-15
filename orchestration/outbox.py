"""§7 — the transactional outbox relay.

A detached job is created in the same transaction as its outbox row, so the job
cannot exist without a record that it still has to be queued. The relay moves
undelivered rows onto the queue backend and marks them delivered.

With the Postgres backend the push happens inside the relay's own transaction,
so delivery is exactly-once. With a Redis backend the push is external and the
mark follows it: at-least-once, which the claim's compare-and-set makes safe
(a job pushed twice is still run once).

If the backend is lost entirely, the undelivered rows are still here and the
delivered ones can be rebuilt from `orch_jobs` (`recovery.rebuild_queue`).
"""
from __future__ import annotations

import logging
from typing import Any

from Backend.db import db_cursor
from Backend.orchestration import control_plane
from Backend.orchestration.contracts import ResourceProfile
from Backend.orchestration.fairness import get_fair_share
from Backend.orchestration.queues import QueueItem, get_queue

log = logging.getLogger("madhav.orchestration.outbox")


def queue_item_for(job: dict[str, Any]) -> QueueItem:
    """Tag a job for fair ordering on its pool's virtual clock."""
    profile = ResourceProfile(**{k: v for k, v in (job.get("resource_profile") or {}).items()
                                 if k in ResourceProfile.__dataclass_fields__})
    tenant = job.get("tenant") or {}
    plan = tenant.get("plan_type") or "default"
    user_key = f"user:{job['user_id']}" if job.get("user_id") is not None else f"org:{job['organization_id']}:system"
    tags = get_fair_share().tag(
        f"queue:{job['queue_class']}",
        organization_id=int(job["organization_id"]),
        user_key=user_key,
        cost=profile.work_units,
        weight=control_plane.plan_weight(plan),
    )
    return QueueItem(
        job_id=int(job["id"]), queue_class=job["queue_class"], organization_id=int(job["organization_id"]),
        gate_priority=int(job["gate_priority"]), gate_rank=int(job["gate_rank"]),
        org_tag=tags.org_tag, user_tag=tags.user_tag,
    )


def deliver_batch(limit: int = 100) -> int:
    """Move up to `limit` due outbox rows onto the queue. Returns how many were delivered."""
    backend = get_queue()
    delivered = 0
    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            SELECT o.id AS outbox_id, j.*
            FROM orch_outbox o JOIN orch_jobs j ON j.id = o.job_id
            WHERE o.delivered_at IS NULL AND o.available_at <= NOW()
            ORDER BY o.available_at, o.id
            FOR UPDATE OF o SKIP LOCKED
            LIMIT %s
            """,
            [limit],
        )
        rows = [dict(r) for r in cur.fetchall()]
        for row in rows:
            outbox_id = row.pop("outbox_id")
            if row["status"] not in ("queued", "retrying"):
                # Cancelled, expired or already running: nothing to deliver.
                cur.execute("UPDATE orch_outbox SET delivered_at = NOW(), last_error = %s WHERE id = %s",
                            [f"skipped: job is {row['status']}", outbox_id])
                continue
            try:
                item = queue_item_for(row)
                backend.push(item, cur=cur if backend.name == "postgres" else None)
                if row["status"] == "retrying":
                    cur.execute("UPDATE orch_jobs SET status = 'queued', queued_at = NOW(), updated_at = NOW() "
                                "WHERE id = %s AND status = 'retrying'", [row["id"]])
                cur.execute("UPDATE orch_outbox SET delivered_at = NOW(), attempts = attempts + 1 WHERE id = %s",
                            [outbox_id])
                delivered += 1
            except Exception as exc:  # the row stays undelivered and is retried next pass
                log.warning("Outbox delivery failed for job %s: %s", row["id"], exc)
                cur.execute("UPDATE orch_outbox SET attempts = attempts + 1, last_error = %s WHERE id = %s",
                            [str(exc)[:500], outbox_id])
    return delivered


def undelivered_count() -> int:
    from Backend.db import fetch_one

    row = fetch_one("SELECT count(*) AS n FROM orch_outbox WHERE delivered_at IS NULL")
    return int((row or {}).get("n") or 0)
