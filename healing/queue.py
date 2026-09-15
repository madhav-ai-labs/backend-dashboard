"""Healing jobs — queued through the Request Manager, run by the AI pool.

Research Mode Phase 2 introduced `model_jobs`, a dedicated durable queue with its
own claim, lease, retry and worker. Request orchestration v3 generalised exactly
that design into `orch_jobs`, so healing is now an ordinary operation and this
module is the healing-shaped view of it. `model_jobs` is retired (it never held
a row).

What is unchanged, because it was right:

* **Dedupe per version.** A check is keyed to the case AND its source version
  (`heal_dedupe_key`). A finished check is the cached answer for that version;
  a changed source is a new key.
* **Priority.** P1 a reviewer's Re-verify, P2 on-demand after research, P3 the
  ingestion backlog. P0 is refused: nobody is waiting on a healing job. A job
  already waiting is promoted by a more urgent request.
* **Yielding and outages are not failures.** The executor hands the job back
  with its attempt refunded (`runtime.JobDeferred`).

What orchestration now provides instead of this module: claim (the AI pool, which
takes P2/P3 work only once the model gate has been idle for the cooldown), leases
and reclaim (the watchdog), retry with backoff and the dead-letter queue, stale
REQUEUE against a new version, audit and provenance.

Statuses are reported in the vocabulary the review screen already speaks:
queued · running · retryable · completed · skipped · permanently_failed.
"""
from __future__ import annotations

import logging
from typing import Any

import psycopg2

from Backend.db import db_cursor, fetch_all, fetch_one, to_jsonable
from Backend.llm.scheduler import P1, P2, P3

log = logging.getLogger("madhav.healing.queue")

JOB_HEAL = "metadata_heal"
OPERATIONS = {P1: "metadata.verify", P2: "metadata.heal", P3: "metadata.heal_backlog"}
HEAL_OPERATIONS = tuple(OPERATIONS.values())

ACTIVE_ORCH = ("created", "queued", "running", "committing", "retrying")
FINISHED = ("completed", "skipped", "permanently_failed")

_COLUMNS = """
    id, job_uid, operation, status, gate_priority AS priority, attempts, max_attempts, case_uid, dedupe_key,
    payload, result, error_code, error_detail AS last_error, locked_by, locked_until, workflow_id,
    created_at, started_at, finished_at, updated_at
"""


def heal_dedupe_key(case_uid: str, source: dict[str, Any]) -> str:
    return f"heal:{case_uid}:{source['source_content_hash']}:{source['metadata_hash']}"


def legacy_status(row: dict[str, Any]) -> str:
    status = row.get("status")
    if status in ("created", "queued"):
        return "queued"
    if status in ("running", "committing"):
        return "running"
    if status == "retrying":
        return "retryable"
    if status in ("succeeded", "degraded"):
        return "skipped" if (row.get("result") or {}).get("heal_status") == "skipped" else "completed"
    if status == "cancelled":
        return "skipped"
    return "permanently_failed"


def _shape(row: dict[str, Any] | None) -> dict[str, Any] | None:
    if row is None:
        return None
    out = dict(row)
    out["orchestration_status"] = row["status"]
    out["status"] = legacy_status(row)
    out["job_type"] = JOB_HEAL
    return to_jsonable(out)


def _by_key(key: str) -> dict[str, Any] | None:
    return fetch_one(f"SELECT {_COLUMNS} FROM orch_jobs WHERE dedupe_key = %s", [key])


# ---------------------------------------------------------------------------
# Enqueue
# ---------------------------------------------------------------------------

def enqueue_heal(
    case_uid: str,
    source: dict[str, Any],
    *,
    priority: int = P2,
    reason: str = "on_demand",
    requeue_finished: bool = False,
) -> dict[str, Any] | None:
    """Queue a healing check for this case at this source version. Idempotent.

    Submitted through the Request Manager as the platform (not as whoever
    happened to trigger it), so it passes the same admission, quota and audit
    path as everything else.
    """
    if priority not in OPERATIONS:
        raise ValueError("healing runs at P1, P2 or P3; P0 is reserved for requests someone is waiting on")
    key = heal_dedupe_key(case_uid, source)
    existing = _by_key(key)
    if existing:
        if existing["status"] in ("created", "queued", "retrying") and priority < int(existing["priority"]):
            _promote(existing, priority)
            existing = _by_key(key)
        elif legacy_status(existing) in FINISHED and requeue_finished:
            reopened = requeue(job_uids=[str(existing["job_uid"])], priority=priority)
            return reopened[0] if reopened else _shape(existing)
        return _shape(existing)

    from Backend.orchestration import control_plane, request_manager

    payload = {
        "case_uid": case_uid,
        "reason": reason,
        "source_content_hash": source["source_content_hash"],
        "metadata_hash": source["metadata_hash"],
        "source_version_no": source.get("version_no"),
    }
    try:
        handle = request_manager.submit(OPERATIONS[priority], payload, control_plane.system_tenant(case_uid=case_uid))
    except psycopg2.errors.UniqueViolation:
        # Two requests raced to queue the same version: the other one won.
        return _shape(_by_key(key))
    return _shape(fetch_one(f"SELECT {_COLUMNS} FROM orch_jobs WHERE id = %s", [handle.job["id"]]))


def _promote(job: dict[str, Any], priority: int) -> None:
    with db_cursor(commit=True) as cur:
        cur.execute("UPDATE orch_jobs SET gate_priority = %s, updated_at = NOW() WHERE id = %s AND gate_priority > %s",
                    [priority, job["id"], priority])
        cur.execute("UPDATE orch_queue_items SET gate_priority = %s WHERE job_id = %s AND gate_priority > %s",
                    [priority, job["id"], priority])


# ---------------------------------------------------------------------------
# Operator tools
# ---------------------------------------------------------------------------

_LEGACY_TO_ORCH = {
    "permanently_failed": ("failed", "dead_letter", "expired", "validation_failed"),
    "retryable": ("retrying",),
    "completed": ("succeeded", "degraded"),
    "skipped": ("succeeded", "cancelled"),
}


def requeue(
    *,
    status: str | None = None,
    job_uids: list[str] | None = None,
    case_uid: str | None = None,
    priority: int | None = None,
    limit: int = 10_000,
) -> list[dict[str, Any]]:
    """Put finished or failed healing jobs back in the queue, attempts reset."""
    if not (status or job_uids or case_uid):
        raise ValueError("requeue needs a status, job ids or a case — it will not requeue everything")
    where = ["operation = ANY(%s)", "status NOT IN ('running', 'committing', 'queued', 'created')"]
    params: list[Any] = [list(HEAL_OPERATIONS)]
    if status:
        if status not in _LEGACY_TO_ORCH:
            raise ValueError(f"unknown status {status!r}")
        where.append("status = ANY(%s)")
        params.append(list(_LEGACY_TO_ORCH[status]))
    if job_uids:
        where.append("job_uid::text = ANY(%s)")
        params.append(job_uids)
    if case_uid:
        where.append("case_uid = %s")
        params.append(case_uid)
    rows = fetch_all(f"SELECT {_COLUMNS} FROM orch_jobs WHERE {' AND '.join(where)} ORDER BY id LIMIT %s", [*params, limit])
    if status:
        rows = [r for r in rows if legacy_status(r) == status]
    reopened = []
    from Backend.orchestration import store

    with db_cursor(commit=True) as cur:
        for row in rows:
            cur.execute(
                """
                UPDATE orch_jobs SET status = 'queued', attempts = 0, error_code = NULL, error_detail = NULL,
                       result = NULL, cancel_requested = FALSE, cancel_reason = NULL, locked_by = NULL,
                       locked_until = NULL, finished_at = NULL, next_attempt_at = NOW(), queued_at = NOW(),
                       gate_priority = COALESCE(%s, gate_priority), expires_at = NOW() + INTERVAL '30 days',
                       updated_at = NOW()
                WHERE id = %s
                RETURNING queue_class
                """,
                [priority, row["id"]],
            )
            queue_class = cur.fetchone()["queue_class"]
            cur.execute("UPDATE orch_workflows SET status = 'running', finished_at = NULL, updated_at = NOW() "
                        "WHERE id = %s", [row["workflow_id"]])
            store.insert_outbox(cur, job_id=row["id"], queue_class=queue_class)
            reopened.append(row["id"])
    if reopened:
        try:
            from Backend.orchestration import workers

            workers.wake()
        except Exception:
            pass
    return [_shape(r) for r in fetch_all(f"SELECT {_COLUMNS} FROM orch_jobs WHERE id = ANY(%s) ORDER BY id", [reopened])]


def latest_for_case(case_uid: str) -> dict[str, Any] | None:
    return _shape(fetch_one(
        f"SELECT {_COLUMNS} FROM orch_jobs WHERE case_uid = %s AND operation = ANY(%s) ORDER BY updated_at DESC LIMIT 1",
        [case_uid, list(HEAL_OPERATIONS)],
    ))


def stats() -> dict[str, Any]:
    rows = fetch_all(
        "SELECT status, result ->> 'heal_status' AS heal_status, gate_priority, count(*) AS n "
        "FROM orch_jobs WHERE operation = ANY(%s) GROUP BY 1, 2, 3",
        [list(HEAL_OPERATIONS)],
    )
    by_status = {s: 0 for s in ("queued", "running", "retryable", "completed", "skipped", "permanently_failed")}
    waiting = {f"p{p}": 0 for p in (P1, P2, P3)}
    for r in rows:
        legacy = legacy_status({"status": r["status"], "result": {"heal_status": r["heal_status"]}})
        by_status[legacy] += int(r["n"])
        if r["status"] in ("created", "queued", "retrying") and int(r["gate_priority"]) in (P1, P2, P3):
            waiting[f"p{int(r['gate_priority'])}"] += int(r["n"])
    recent = fetch_one(
        """
        SELECT count(*) FILTER (WHERE finished_at > NOW() - INTERVAL '1 hour') AS finished_last_hour,
               min(created_at) FILTER (WHERE status IN ('queued', 'retrying')) AS oldest_waiting,
               count(*) FILTER (WHERE status IN ('running', 'committing') AND locked_until < NOW()) AS expired_leases
        FROM orch_jobs WHERE operation = ANY(%s)
        """,
        [list(HEAL_OPERATIONS)],
    ) or {}
    running = fetch_all(
        "SELECT job_uid, case_uid, gate_priority AS priority, attempts, locked_by, locked_until, started_at "
        "FROM orch_jobs WHERE operation = ANY(%s) AND status IN ('running', 'committing') ORDER BY started_at",
        [list(HEAL_OPERATIONS)],
    )
    outcomes = {r["outcome"]: r["n"] for r in fetch_all(
        "SELECT COALESCE(result->>'outcome', status) AS outcome, count(*) AS n FROM orch_jobs "
        "WHERE operation = ANY(%s) AND status IN ('succeeded', 'degraded') GROUP BY 1",
        [list(HEAL_OPERATIONS)],
    )}
    return to_jsonable({
        "job_type": JOB_HEAL,
        "by_status": by_status,
        "waiting_by_priority": waiting,
        "outcomes": outcomes,
        "running": running,
        **recent,
    })
