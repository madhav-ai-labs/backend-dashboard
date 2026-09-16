"""Postgres persistence for requests, workflows, jobs, tasks and the outbox.

Functions that take `cur` run inside the caller's transaction — that is how a
request, its workflow, its jobs, its outbox rows and its audit event are created
together or not at all. Functions without `cur` are single statements.

Every state change on a job is a compare-and-set on its current status, so two
actors (a worker and a cancel, a worker and the watchdog) can never both win.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Iterable

from Backend.db import as_jsonb, db_cursor, execute, fetch_all, fetch_one, to_jsonable
from Backend.orchestration.contracts import ACTIVE_JOB_STATUSES, JobStatus

_JOB_COLUMNS = """
    id, job_uid, workflow_id, request_id, organization_id, user_id, matter_id, case_uid, operation,
    step_key, depends_on, tenant, queue_class, execution_mode, priority_class, gate_priority, gate_rank,
    slo_class, resource_profile, version_snapshot, payload, status, attempts, max_attempts,
    next_attempt_at, locked_by, locked_until, deadline_at, expires_at, cancel_requested, cancel_reason,
    result, error_code, error_detail, validation_status, degradation, stale_decision, model_name,
    tokens_input, tokens_output, cost_estimate, cost_actual, llm_latency_ms, dedupe_key, worker_id,
    created_at, queued_at, started_at, finished_at, updated_at
"""

ACTIVE = [s.value for s in ACTIVE_JOB_STATUSES]


def now() -> datetime:
    return datetime.now(timezone.utc)


# ---------------------------------------------------------------------------
# Creation (inside the submit transaction)
# ---------------------------------------------------------------------------

def insert_request(cur, *, tenant, operation: str, mode: str, idempotency_key: str | None,
                   idempotency_scope: str | None, fingerprint: str) -> dict[str, Any]:
    cur.execute(
        """
        INSERT INTO orch_requests (organization_id, user_id, matter_id, case_uid, operation, execution_mode,
                                   idempotency_key, idempotency_scope, request_fingerprint)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
        RETURNING id, request_uid, created_at
        """,
        [tenant.organization_id, tenant.user_id, tenant.matter_id, tenant.case_uid, operation, mode,
         idempotency_key, idempotency_scope, fingerprint],
    )
    return dict(cur.fetchone())


def insert_workflow(cur, *, request_id: int, tenant, operation: str, total_steps: int) -> dict[str, Any]:
    cur.execute(
        """
        INSERT INTO orch_workflows (request_id, organization_id, user_id, operation, progress)
        VALUES (%s, %s, %s, %s, %s)
        RETURNING id, workflow_uid
        """,
        [request_id, tenant.organization_id, tenant.user_id, operation,
         as_jsonb({"total": total_steps, "done": 0, "failed": 0})],
    )
    row = dict(cur.fetchone())
    cur.execute("UPDATE orch_requests SET workflow_id = %s WHERE id = %s", [row["id"], request_id])
    return row


def insert_job(cur, *, workflow_id: int, request_id: int, tenant, operation: str, step_key: str,
               depends_on: Iterable[str], queue_class: str, mode: str, priority_class: str,
               gate_priority: int, gate_rank: int, slo_class: str, resource_profile: dict[str, Any],
               version_snapshot: dict[str, Any], payload: dict[str, Any], status: str, max_attempts: int,
               expires_at: datetime | None, dedupe_key: str | None) -> dict[str, Any]:
    cur.execute(
        f"""
        INSERT INTO orch_jobs (workflow_id, request_id, organization_id, user_id, matter_id, case_uid,
            operation, step_key, depends_on, tenant, queue_class, execution_mode, priority_class,
            gate_priority, gate_rank, slo_class, resource_profile, version_snapshot, payload, status,
            max_attempts, expires_at, dedupe_key, queued_at)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                CASE WHEN %s = 'queued' THEN NOW() END)
        RETURNING {_JOB_COLUMNS}
        """,
        [workflow_id, request_id, tenant.organization_id, tenant.user_id, tenant.matter_id, tenant.case_uid,
         operation, step_key, list(depends_on), as_jsonb(tenant.as_dict()), queue_class, mode, priority_class,
         gate_priority, gate_rank, slo_class, as_jsonb(to_jsonable(resource_profile)),
         as_jsonb(to_jsonable(version_snapshot)), as_jsonb(to_jsonable(payload)), status, max_attempts,
         expires_at, dedupe_key, status],
    )
    return dict(cur.fetchone())


def insert_outbox(cur, *, job_id: int, queue_class: str, delay_s: float = 0.0) -> None:
    cur.execute(
        "INSERT INTO orch_outbox (job_id, queue_class, available_at) "
        "VALUES (%s, %s, NOW() + make_interval(secs => %s))",
        [job_id, queue_class, max(0.0, float(delay_s))],
    )


# ---------------------------------------------------------------------------
# Reads
# ---------------------------------------------------------------------------

def get_job(job_id: int | None = None, *, uid: str | None = None) -> dict[str, Any] | None:
    if uid is not None:
        return fetch_one(f"SELECT {_JOB_COLUMNS} FROM orch_jobs WHERE job_uid::text = %s", [str(uid)])
    return fetch_one(f"SELECT {_JOB_COLUMNS} FROM orch_jobs WHERE id = %s", [job_id])


def jobs_for_workflow(workflow_id: int, cur=None) -> list[dict[str, Any]]:
    sql = f"SELECT {_JOB_COLUMNS} FROM orch_jobs WHERE workflow_id = %s ORDER BY id"
    if cur is not None:
        cur.execute(sql, [workflow_id])
        return [dict(r) for r in cur.fetchall()]
    return fetch_all(sql, [workflow_id])


def get_workflow(workflow_id: int | None = None, *, uid: str | None = None) -> dict[str, Any] | None:
    cols = "id, workflow_uid, request_id, organization_id, user_id, operation, status, current_step, progress, result, error_code, error_detail, created_at, started_at, finished_at, updated_at"
    if uid is not None:
        return fetch_one(f"SELECT {cols} FROM orch_workflows WHERE workflow_uid::text = %s", [str(uid)])
    return fetch_one(f"SELECT {cols} FROM orch_workflows WHERE id = %s", [workflow_id])


def get_request(request_id: int | None = None, *, uid: str | None = None) -> dict[str, Any] | None:
    cols = "id, request_uid, organization_id, user_id, operation, execution_mode, idempotency_key, status, workflow_id, response, created_at, updated_at, expires_at, request_fingerprint"
    if uid is not None:
        return fetch_one(f"SELECT {cols} FROM orch_requests WHERE request_uid::text = %s", [str(uid)])
    return fetch_one(f"SELECT {cols} FROM orch_requests WHERE id = %s", [request_id])


def list_jobs(*, organization_id: int, user_id: int | None = None, operation: str | None = None,
              statuses: list[str] | None = None, matter_id: int | None = None, limit: int = 50) -> list[dict[str, Any]]:
    where, params = ["organization_id = %s"], [organization_id]
    if user_id is not None:
        where.append("user_id = %s")
        params.append(user_id)
    if operation:
        where.append("operation = %s")
        params.append(operation)
    if statuses:
        where.append("status = ANY(%s)")
        params.append(statuses)
    if matter_id is not None:
        where.append("matter_id = %s")
        params.append(matter_id)
    return fetch_all(
        f"SELECT {_JOB_COLUMNS} FROM orch_jobs WHERE {' AND '.join(where)} ORDER BY id DESC LIMIT %s",
        [*params, limit],
    )


# ---------------------------------------------------------------------------
# Transitions — all compare-and-set
# ---------------------------------------------------------------------------

def claim(job_id: int, worker_id: str, lease_s: float, *, deadline_s: float | None) -> dict[str, Any] | None:
    """created | queued | retrying -> running. None if someone else won or it was cancelled."""
    rows = execute(
        f"""
        UPDATE orch_jobs
        SET status = 'running', locked_by = %s, locked_until = NOW() + make_interval(secs => %s),
            attempts = attempts + 1, worker_id = %s, started_at = COALESCE(started_at, NOW()),
            deadline_at = CASE WHEN %s::double precision IS NULL THEN NULL
                               ELSE NOW() + make_interval(secs => %s::double precision) END,
            updated_at = NOW()
        WHERE id = %s AND status IN ('created', 'queued', 'retrying') AND NOT cancel_requested
        RETURNING {_JOB_COLUMNS}
        """,
        [worker_id, lease_s, worker_id, deadline_s, deadline_s, job_id],
    )
    return rows[0] if rows else None


def heartbeat(job_id: int, worker_id: str, lease_s: float) -> dict[str, Any] | None:
    """Renew the lease. Returns (cancel_requested, status) so the job can notice a cancel."""
    rows = execute(
        """
        UPDATE orch_jobs SET locked_until = NOW() + make_interval(secs => %s), updated_at = NOW()
        WHERE id = %s AND locked_by = %s AND status IN ('running', 'committing')
        RETURNING cancel_requested, cancel_reason, status, deadline_at, gate_priority, gate_rank
        """,
        [lease_s, job_id, worker_id],
    )
    return rows[0] if rows else None


def begin_commit(job_id: int, worker_id: str) -> bool:
    """running ∧ ¬cancel_requested -> committing. From here a cancel is refused."""
    rows = execute(
        """
        UPDATE orch_jobs SET status = 'committing', updated_at = NOW()
        WHERE id = %s AND locked_by = %s AND status = 'running' AND NOT cancel_requested
        RETURNING id
        """,
        [job_id, worker_id],
    )
    return bool(rows)


def request_cancel(job_id: int, reason: str) -> dict[str, Any] | None:
    """Flag a job for cancellation. A queued job is cancelled outright."""
    with db_cursor(commit=True) as cur:
        cur.execute(
            f"""
            UPDATE orch_jobs SET cancel_requested = TRUE, cancel_reason = %s, updated_at = NOW()
            WHERE id = %s AND status IN ('created', 'queued', 'running', 'retrying')
            RETURNING {_JOB_COLUMNS}
            """,
            [reason, job_id],
        )
        row = cur.fetchone()
        if not row:
            return None
        row = dict(row)
        if row["status"] in ("created", "queued", "retrying"):
            cur.execute(
                """
                UPDATE orch_jobs SET status = 'cancelled', error_code = 'cancelled', error_detail = %s,
                       finished_at = NOW(), updated_at = NOW()
                WHERE id = %s AND status IN ('created', 'queued', 'retrying')
                """,
                [reason, job_id],
            )
            cur.execute("DELETE FROM orch_queue_items WHERE job_id = %s", [job_id])
            cur.execute("UPDATE orch_outbox SET delivered_at = NOW(), last_error = 'cancelled' "
                        "WHERE job_id = %s AND delivered_at IS NULL", [job_id])
            row["status"] = "cancelled"
        return row


def finish(cur, job: dict[str, Any], *, status: JobStatus, result: dict[str, Any] | None = None,
           error_code: str | None = None, error_detail: str | None = None,
           validation_status: str | None = None, degradation: dict[str, Any] | None = None,
           stale_decision: dict[str, Any] | None = None) -> bool:
    """running | committing -> a terminal status, only for the worker holding the lease."""
    cur.execute(
        """
        UPDATE orch_jobs
        SET status = %s, result = %s, error_code = %s, error_detail = %s, validation_status = %s,
            degradation = COALESCE(%s, degradation), stale_decision = COALESCE(%s, stale_decision),
            locked_by = NULL, locked_until = NULL, finished_at = NOW(), updated_at = NOW()
        WHERE id = %s AND status IN ('running', 'committing') AND locked_by IS NOT DISTINCT FROM %s
        RETURNING id
        """,
        [status.value, as_jsonb(to_jsonable(result)) if result is not None else None, error_code,
         (error_detail or "")[:4000] or None, validation_status,
         as_jsonb(to_jsonable(degradation)) if degradation else None,
         as_jsonb(to_jsonable(stale_decision)) if stale_decision else None,
         job["id"], job.get("locked_by")],
    )
    return cur.fetchone() is not None


def schedule_retry(cur, job: dict[str, Any], *, delay_s: float, error_code: str, error_detail: str) -> None:
    cur.execute(
        """
        UPDATE orch_jobs
        SET status = 'retrying', error_code = %s, error_detail = %s, locked_by = NULL, locked_until = NULL,
            next_attempt_at = NOW() + make_interval(secs => %s), updated_at = NOW()
        WHERE id = %s AND status IN ('running', 'committing')
        """,
        [error_code, error_detail[:4000], delay_s, job["id"]],
    )
    insert_outbox(cur, job_id=job["id"], queue_class=job["queue_class"], delay_s=delay_s)


def requeue(cur, job: dict[str, Any], *, reset_attempt: bool, version_snapshot: dict[str, Any] | None = None,
            payload: dict[str, Any] | None = None, reason: str | None = None, delay_s: float = 0.0,
            dedupe_key: str | None = None) -> None:
    """Back to the queue without it counting as a failure (stale REQUEUE, yield, deferral, shutdown).

    `dedupe_key` moves the job's exactly-once key along with its inputs — a job
    requeued against a new version is the job FOR that version. If another job
    already holds that key, the caller gets the UniqueViolation.
    """
    cur.execute(
        """
        UPDATE orch_jobs
        SET status = 'queued', locked_by = NULL, locked_until = NULL,
            next_attempt_at = NOW() + make_interval(secs => %s),
            attempts = CASE WHEN %s THEN GREATEST(attempts - 1, 0) ELSE attempts END,
            version_snapshot = COALESCE(%s, version_snapshot), payload = COALESCE(%s, payload),
            dedupe_key = COALESCE(%s, dedupe_key),
            execution_mode = CASE WHEN execution_mode = 'attached' THEN 'detached' ELSE execution_mode END,
            error_detail = COALESCE(%s, error_detail), queued_at = NOW(), updated_at = NOW()
        WHERE id = %s
        """,
        [max(0.0, float(delay_s)), reset_attempt,
         as_jsonb(to_jsonable(version_snapshot)) if version_snapshot is not None else None,
         as_jsonb(to_jsonable(payload)) if payload is not None else None, dedupe_key, reason, job["id"]],
    )
    insert_outbox(cur, job_id=job["id"], queue_class=job["queue_class"], delay_s=delay_s)


def promote(job_id: int, gate_priority: int, gate_rank: int = 0) -> dict[str, Any] | None:
    """Raise an active job's place on the model gate — never lower it.

    Updates the job and, when it is waiting, its queue entry, in one transaction.
    Returns the job's (status, gate_priority, gate_rank) after the update, or
    None when the job is no longer active. A running job's new priority reaches
    its executor through `runtime.promote_in_process`.
    """
    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            UPDATE orch_jobs
            SET gate_priority = %s, gate_rank = %s,
                priority_class = CASE WHEN %s = 0 AND priority_class IN ('background', 'bulk')
                                      THEN 'normal' ELSE priority_class END,
                updated_at = NOW()
            WHERE id = %s AND status IN ('created', 'queued', 'running', 'committing', 'retrying')
              AND (gate_priority, gate_rank) > (%s, %s)
            """,
            [gate_priority, gate_rank, gate_priority, job_id, gate_priority, gate_rank],
        )
        cur.execute(
            "UPDATE orch_queue_items SET gate_priority = %s, gate_rank = %s "
            "WHERE job_id = %s AND (gate_priority, gate_rank) > (%s, %s)",
            [gate_priority, gate_rank, job_id, gate_priority, gate_rank],
        )
        cur.execute(
            "SELECT status, gate_priority, gate_rank FROM orch_jobs WHERE id = %s "
            "AND status IN ('created', 'queued', 'running', 'committing', 'retrying')",
            [job_id],
        )
        row = cur.fetchone()
    return dict(row) if row else None


def record_cost(job_id: int, *, model: str | None, tokens_in: int, tokens_out: int, latency_ms: int,
                cost_estimate: float, cost_actual: float) -> None:
    execute(
        """
        UPDATE orch_jobs
        SET model_name = COALESCE(%s, model_name), tokens_input = tokens_input + %s,
            tokens_output = tokens_output + %s, llm_latency_ms = llm_latency_ms + %s,
            cost_estimate = cost_estimate + %s, cost_actual = cost_actual + %s, updated_at = NOW()
        WHERE id = %s
        """,
        [model, tokens_in, tokens_out, latency_ms, cost_estimate, cost_actual, job_id],
    )


def start_task(job_id: int, name: str) -> int:
    rows = execute("INSERT INTO orch_tasks (job_id, name) VALUES (%s, %s) RETURNING id", [job_id, name])
    return int(rows[0]["id"])


def end_task(task_id: int, status: str, detail: dict[str, Any] | None = None) -> None:
    execute(
        "UPDATE orch_tasks SET status = %s, detail = %s, finished_at = NOW() WHERE id = %s",
        [status, as_jsonb(to_jsonable(detail or {})), task_id],
    )


def update_operation_stats(cur, operation: str, *, wait_ms: float, exec_ms: float, tokens: float) -> None:
    """Exponentially weighted actuals — what admission estimates from (§11, §12)."""
    cur.execute(
        """
        INSERT INTO operation_stats (operation, samples, avg_wait_ms, avg_exec_ms, max_exec_ms, avg_tokens)
        VALUES (%s, 1, %s, %s, %s, %s)
        ON CONFLICT (operation) DO UPDATE SET
            samples = operation_stats.samples + 1,
            avg_wait_ms = operation_stats.avg_wait_ms * 0.8 + EXCLUDED.avg_wait_ms * 0.2,
            avg_exec_ms = operation_stats.avg_exec_ms * 0.8 + EXCLUDED.avg_exec_ms * 0.2,
            max_exec_ms = GREATEST(operation_stats.max_exec_ms, EXCLUDED.max_exec_ms),
            avg_tokens = operation_stats.avg_tokens * 0.8 + EXCLUDED.avg_tokens * 0.2,
            updated_at = NOW()
        """,
        [operation, wait_ms, exec_ms, exec_ms, tokens],
    )


def operation_stats(operation: str) -> dict[str, Any] | None:
    return fetch_one("SELECT * FROM operation_stats WHERE operation = %s", [operation])
