"""§36 — recovery: Postgres is the source of truth, everything else is rebuilt.

On startup, and on demand from the operations screen or the drill:

* **Expired leases** — a process died mid-job: RUNNING jobs go back to the queue
  with backoff, COMMITTING jobs go to the dead-letter queue for a person to look
  at (`workers.reclaim`). Only leases that have actually expired are touched, so
  another live process's jobs are never stolen.
* **The queue backend** — rebuilt from `orch_jobs` for every queued or retrying
  job it does not hold. Losing Redis (or truncating `orch_queue_items`) loses
  nothing but a few seconds.
* **The outbox** — undelivered rows are simply delivered; that is what the relay
  does anyway.
* **Breakers and dependency health** — reloaded from `dependency_health`, so a
  restarted process does not hammer a dependency that was failing a minute ago.

Dead-letter replay lives here too: an operator decides a dead-lettered job is
safe to run again. A `commit_interrupted` job may already have written, so it
needs `force` — an explicit statement that someone checked.
"""
from __future__ import annotations

import logging
from typing import Any

from Backend.db import db_cursor, fetch_all
from Backend.orchestration import audit, outbox, store
from Backend.orchestration.contracts import AuditEventType, OrchestrationError
from Backend.orchestration.queues import get_queue

log = logging.getLogger("madhav.orchestration.recovery")


def rebuild_queue() -> int:
    """Push every runnable job the backend does not hold. Returns how many."""
    backend = get_queue()
    rows = fetch_all(
        """
        SELECT j.* FROM orch_jobs j
        WHERE j.status IN ('queued', 'retrying')
          AND NOT EXISTS (SELECT 1 FROM orch_outbox o WHERE o.job_id = j.id AND o.delivered_at IS NULL)
          AND NOT EXISTS (SELECT 1 FROM orch_queue_items q WHERE q.job_id = j.id)
        ORDER BY j.id
        LIMIT 10000
        """
    )
    pushed = 0
    for row in rows:
        item = outbox.queue_item_for(row)
        delay = 0.0
        if row.get("next_attempt_at") is not None:
            delay = max(0.0, (row["next_attempt_at"] - store.now()).total_seconds())
        from dataclasses import replace

        backend.push(replace(item, delay_s=delay))
        pushed += 1
    return pushed


def restore_dependency_state() -> int:
    from Backend.orchestration.breakers import OPEN, get_breaker
    from Backend.orchestration.health import get_health

    health = get_health()
    health.restore()
    restored = 0
    for row in fetch_all("SELECT dependency, breaker_state FROM dependency_health WHERE breaker_state = 'open'"):
        get_breaker(row["dependency"]).force(OPEN)
        restored += 1
    return restored


def recover() -> dict[str, Any]:
    from Backend.orchestration.workers import _reclaim_expired_leases

    reclaimed, dead = _reclaim_expired_leases()
    rebuilt = rebuild_queue()
    delivered = outbox.deliver_batch(limit=1000)
    try:
        breakers = restore_dependency_state()
    except Exception as exc:  # health is an optimisation on restart, never a blocker
        log.warning("Could not restore dependency state: %s", exc)
        breakers = 0
    summary = {"reclaimed": reclaimed, "dead_lettered": dead, "queue_rebuilt": rebuilt,
               "outbox_delivered": delivered, "breakers_restored": breakers}
    if any(summary.values()):
        log.info("Orchestration recovery: %s", summary)
    return summary


# ---------------------------------------------------------------------------
# Dead-letter queue
# ---------------------------------------------------------------------------

def dead_letters(organization_id: int, limit: int = 100) -> list[dict[str, Any]]:
    return fetch_all(
        """
        SELECT job_uid::text AS job_id, operation, error_code, error_detail, attempts, max_attempts,
               user_id, case_uid, created_at, finished_at
        FROM orch_jobs WHERE organization_id = %s AND status = 'dead_letter'
        ORDER BY finished_at DESC NULLS LAST LIMIT %s
        """,
        [organization_id, limit],
    )


def replay_dead_letter(job_uid: str, tenant, *, force: bool = False) -> dict[str, Any]:
    with db_cursor(commit=True) as cur:
        cur.execute(
            "SELECT * FROM orch_jobs WHERE job_uid::text = %s AND organization_id = %s FOR UPDATE",
            [job_uid, tenant.organization_id],
        )
        row = cur.fetchone()
        if not row:
            raise OrchestrationError("not_found", "No such job.")
        job = dict(row)
        if job["status"] != "dead_letter":
            raise OrchestrationError("conflict", f"Only dead-lettered jobs can be replayed; this one is {job['status']}.")
        if job["error_code"] == "commit_interrupted" and not force:
            raise OrchestrationError(
                "conflict",
                "This job was interrupted while saving and may already have written. "
                "Check the result, then replay with force.",
            )
        cur.execute(
            """
            UPDATE orch_jobs SET status = 'queued', attempts = 0, error_code = NULL, error_detail = NULL,
                   execution_mode = 'detached', cancel_requested = FALSE, cancel_reason = NULL,
                   locked_by = NULL, locked_until = NULL, finished_at = NULL, queued_at = NOW(),
                   expires_at = NOW() + INTERVAL '1 day', updated_at = NOW()
            WHERE id = %s
            """,
            [job["id"]],
        )
        cur.execute("UPDATE orch_workflows SET status = 'running', finished_at = NULL, updated_at = NOW() "
                    "WHERE id = %s", [job["workflow_id"]])
        store.insert_outbox(cur, job_id=job["id"], queue_class=job["queue_class"])
        audit.write(cur, AuditEventType.JOB_STARTED, organization_id=tenant.organization_id, actor_id=tenant.user_id,
                    resource_type="job", resource_id=job_uid, job_id=job["id"],
                    metadata={"operation": job["operation"], "replayed_from_dead_letter": True, "forced": force,
                              "previous_error": job["error_code"]})
    from Backend.orchestration import workers

    workers.wake()
    return {"job_id": job_uid, "status": "queued"}
