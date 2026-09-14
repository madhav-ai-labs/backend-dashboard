"""The durable model-job queue (`model_jobs`).

Postgres rather than Redis, which this deployment does not run, and rather than
the in-memory `jobs/` store, which forgets everything on restart. The ~40,000-case
healing backlog is a workload that has to survive restarts, retries and a worker
dying mid-job, and one table gives all of that:

* **Dedupe per version.** `dedupe_key` is unique across every status, and for
  healing it names the case AND its source version. A completed row is therefore
  the cached result for that version: the same version is never processed twice,
  and a changed source is a new key, so the case becomes eligible again.
* **Claim with SKIP LOCKED**, best priority first, oldest first within it — safe
  if a second worker is ever added.
* **Leases.** A running job holds `locked_until`. A worker that dies stops
  renewing it; the job becomes claimable again and that counts as an attempt.
* **Bounded retries** with exponential backoff, then `permanently_failed`.
* **Yielding is not failing.** A job that gives the model back to user work
  returns to the queue with its attempt refunded.
"""
from __future__ import annotations

import logging
from typing import Any

from Backend.config import get_settings
from Backend.db import as_jsonb, execute, fetch_all, fetch_one, to_jsonable
from Backend.llm.scheduler import P1, P2, P3

log = logging.getLogger("madhav.healing.queue")

JOB_HEAL = "metadata_heal"

CLAIMABLE = ("queued", "retryable")
ACTIVE = ("queued", "retryable", "running")
FINISHED = ("completed", "skipped", "permanently_failed")

#: First retry after this long; each later one waits 4x longer, capped at an hour.
BACKOFF_BASE_SECONDS = 30
BACKOFF_CAP_SECONDS = 3600


def heal_dedupe_key(case_uid: str, source: dict[str, Any]) -> str:
    return f"heal:{case_uid}:{source['source_content_hash']}:{source['metadata_hash']}"


def backoff_seconds(attempts: int) -> int:
    return min(BACKOFF_CAP_SECONDS, BACKOFF_BASE_SECONDS * (4 ** max(0, attempts - 1)))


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
    """Queue a healing check for this case at this source version.

    Idempotent. A job already waiting is promoted if this request is more urgent
    (a reviewer's Re-verify lifts a queued backlog job to P1). A finished job is
    left alone — it IS the cached answer for this version — unless
    `requeue_finished`, which only an explicit user action passes.
    """
    if priority not in (P1, P2, P3):
        raise ValueError("healing runs at P1, P2 or P3; P0 is reserved for requests someone is waiting on")
    key = heal_dedupe_key(case_uid, source)
    settings = get_settings()
    rows = execute(
        """
        INSERT INTO model_jobs (job_type, priority, dedupe_key, case_uid, source_version_id, payload, max_attempts)
        VALUES (%s, %s, %s, %s, %s, %s, %s)
        ON CONFLICT (dedupe_key) DO UPDATE
            SET priority = LEAST(model_jobs.priority, EXCLUDED.priority),
                updated_at = NOW()
            WHERE model_jobs.status IN ('queued', 'retryable')
              AND EXCLUDED.priority < model_jobs.priority
        RETURNING *
        """,
        [JOB_HEAL, priority, key, case_uid, source.get("id"),
         as_jsonb({"reason": reason, "source_version_no": source.get("version_no")}),
         int(settings.healing_max_attempts)],
    )
    if rows:
        return rows[0]
    existing = fetch_one("SELECT * FROM model_jobs WHERE dedupe_key = %s", [key])
    if existing and requeue_finished and existing["status"] in FINISHED:
        requeued = requeue(job_uids=[str(existing["job_uid"])], priority=priority)
        return requeued[0] if requeued else existing
    return existing


# ---------------------------------------------------------------------------
# Claim / lease / finish
# ---------------------------------------------------------------------------

def claim(worker_id: str, *, job_type: str = JOB_HEAL, lease_seconds: int | None = None) -> dict[str, Any] | None:
    """Take the most important claimable job, or reclaim one whose lease expired."""
    lease = int(lease_seconds or get_settings().healing_lease_seconds)
    # A job whose worker died never reached `fail()`, so its attempts were never
    # judged. Without this, a job that kills the process would be reclaimed and
    # kill it again, forever. An expired lease on the final attempt is final.
    execute(
        """
        UPDATE model_jobs
        SET status = 'permanently_failed', locked_by = NULL, locked_until = NULL, finished_at = NOW(),
            last_error = COALESCE(last_error || ' | ', '') || 'lease expired on the final attempt (worker stopped)',
            updated_at = NOW()
        WHERE job_type = %s AND status = 'running' AND locked_until < NOW() AND attempts >= max_attempts
        """,
        [job_type],
    )
    rows = execute(
        """
        UPDATE model_jobs
        SET status = 'running', locked_by = %s,
            locked_until = NOW() + make_interval(secs => %s),
            attempts = attempts + 1,
            started_at = COALESCE(started_at, NOW()),
            updated_at = NOW()
        WHERE id = (
            SELECT id FROM model_jobs
            WHERE job_type = %s
              AND ((status IN ('queued', 'retryable') AND next_attempt_at <= NOW())
                   OR (status = 'running' AND locked_until < NOW()))
            ORDER BY priority, next_attempt_at, id
            FOR UPDATE SKIP LOCKED
            LIMIT 1
        )
        RETURNING *
        """,
        [worker_id, lease, job_type],
    )
    return rows[0] if rows else None


def heartbeat(job: dict[str, Any], worker_id: str, *, lease_seconds: int | None = None) -> bool:
    lease = int(lease_seconds or get_settings().healing_lease_seconds)
    rows = execute(
        """
        UPDATE model_jobs SET locked_until = NOW() + make_interval(secs => %s), updated_at = NOW()
        WHERE id = %s AND status = 'running' AND locked_by = %s
        RETURNING id
        """,
        [lease, job["id"], worker_id],
    )
    return bool(rows)


def complete(job: dict[str, Any], *, status: str = "completed", result: dict[str, Any] | None = None) -> None:
    if status not in ("completed", "skipped"):
        raise ValueError("complete() takes completed or skipped")
    execute(
        """
        UPDATE model_jobs
        SET status = %s, result = %s, last_error = NULL, locked_by = NULL, locked_until = NULL,
            finished_at = NOW(), updated_at = NOW()
        WHERE id = %s
        """,
        [status, as_jsonb(to_jsonable(result or {})), job["id"]],
    )


def fail(job: dict[str, Any], error: str, *, retryable: bool = True) -> str:
    """Record a failure. Returns the status the job ended in."""
    attempts = int(job.get("attempts") or 0)
    final = not retryable or attempts >= int(job.get("max_attempts") or 1)
    status = "permanently_failed" if final else "retryable"
    execute(
        """
        UPDATE model_jobs
        SET status = %s, last_error = %s, locked_by = NULL, locked_until = NULL,
            next_attempt_at = NOW() + make_interval(secs => %s),
            finished_at = CASE WHEN %s THEN NOW() ELSE finished_at END,
            updated_at = NOW()
        WHERE id = %s
        """,
        [status, (error or "")[:4000], 0 if final else backoff_seconds(attempts), final, job["id"]],
    )
    return status


def release(job: dict[str, Any], *, yielded: bool) -> None:
    """Put a job back without it counting as an attempt — it did not fail.

    `yielded`: the scheduler asked for the model back. Otherwise the worker is
    shutting down.
    """
    execute(
        """
        UPDATE model_jobs
        SET status = 'queued', attempts = GREATEST(attempts - 1, 0),
            yields = yields + %s, locked_by = NULL, locked_until = NULL,
            next_attempt_at = NOW(), updated_at = NOW()
        WHERE id = %s AND status = 'running'
        """,
        [1 if yielded else 0, job["id"]],
    )


def defer(job: dict[str, Any], *, seconds: int, reason: str) -> None:
    """Try again later without spending an attempt (e.g. no model is configured)."""
    execute(
        """
        UPDATE model_jobs
        SET status = 'queued', attempts = GREATEST(attempts - 1, 0), last_error = %s,
            locked_by = NULL, locked_until = NULL,
            next_attempt_at = NOW() + make_interval(secs => %s), updated_at = NOW()
        WHERE id = %s
        """,
        [reason, seconds, job["id"]],
    )


# ---------------------------------------------------------------------------
# Operator tools
# ---------------------------------------------------------------------------

def requeue(
    *,
    status: str | None = None,
    job_uids: list[str] | None = None,
    case_uid: str | None = None,
    priority: int | None = None,
    job_type: str = JOB_HEAL,
    limit: int = 10_000,
) -> list[dict[str, Any]]:
    """Put finished or failed jobs back in the queue, attempts reset."""
    where, params = ["job_type = %s", "status <> 'running'"], [job_type]
    if status:
        where.append("status = %s")
        params.append(status)
    if job_uids:
        where.append("job_uid::text = ANY(%s)")
        params.append(job_uids)
    if case_uid:
        where.append("case_uid = %s")
        params.append(case_uid)
    if len(where) == 2:
        raise ValueError("requeue needs a status, job ids or a case — it will not requeue everything")
    set_priority = "priority = %s," if priority is not None else ""
    return execute(
        f"""
        UPDATE model_jobs
        SET status = 'queued', {set_priority} attempts = 0, last_error = NULL, result = NULL,
            next_attempt_at = NOW(), finished_at = NULL, locked_by = NULL, locked_until = NULL,
            updated_at = NOW()
        WHERE id IN (SELECT id FROM model_jobs WHERE {' AND '.join(where)} ORDER BY id LIMIT %s)
        RETURNING *
        """,
        ([priority] if priority is not None else []) + params + [limit],
    ) or []


def stats(job_type: str = JOB_HEAL) -> dict[str, Any]:
    by_status = {r["status"]: r["n"] for r in fetch_all(
        "SELECT status, count(*) AS n FROM model_jobs WHERE job_type = %s GROUP BY status", [job_type]
    )}
    by_priority = {int(r["priority"]): r["n"] for r in fetch_all(
        "SELECT priority, count(*) AS n FROM model_jobs WHERE job_type = %s AND status = ANY(%s) GROUP BY priority",
        [job_type, list(ACTIVE)],
    )}
    recent = fetch_one(
        """
        SELECT count(*) FILTER (WHERE finished_at > NOW() - INTERVAL '1 hour') AS finished_last_hour,
               min(created_at) FILTER (WHERE status IN ('queued', 'retryable')) AS oldest_waiting,
               count(*) FILTER (WHERE status = 'running' AND locked_until < NOW()) AS expired_leases,
               COALESCE(sum(yields), 0) AS total_yields
        FROM model_jobs WHERE job_type = %s
        """,
        [job_type],
    ) or {}
    running = fetch_all(
        """
        SELECT job_uid, case_uid, priority, attempts, locked_by, locked_until, started_at
        FROM model_jobs WHERE job_type = %s AND status = 'running' ORDER BY started_at
        """,
        [job_type],
    )
    outcomes = {r["outcome"]: r["n"] for r in fetch_all(
        """
        SELECT COALESCE(result->>'outcome', status) AS outcome, count(*) AS n
        FROM model_jobs WHERE job_type = %s AND status IN ('completed', 'skipped') GROUP BY 1
        """,
        [job_type],
    )}
    return to_jsonable({
        "job_type": job_type,
        "by_status": {s: by_status.get(s, 0) for s in
                      ("queued", "running", "retryable", "completed", "skipped", "permanently_failed")},
        "waiting_by_priority": {f"p{p}": by_priority.get(p, 0) for p in (P1, P2, P3)},
        "outcomes": outcomes,
        "running": running,
        **recent,
    })

