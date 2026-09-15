"""§3 — the Workflow Engine: sequencing on top of the queues, not instead of them.

A request becomes a workflow; a workflow is a small DAG of jobs. Every job still
flows through the same FAST / AI / HEAVY queues, scheduler and workers — this
module only decides WHEN each job becomes runnable and what the workflow's state
is as its jobs finish:

* a step runs once every step it depends on has succeeded (fan-in), and several
  steps depending on one step run side by side (fan-out);
* a failed job is retried at the JOB level — completed steps are never re-run;
* a step whose dependency failed or was cancelled is skipped (cancelled), and the
  workflow ends PARTIALLY_FAILED if anything useful still completed;
* cancelling a workflow cancels every job still active in it.

Everything here runs inside the transaction that finished the job, so a workflow
can never be left believing a step is waiting on a job that already completed.
"""
from __future__ import annotations

from datetime import timedelta
from typing import Any

from Backend.db import as_jsonb, db_cursor, to_jsonable
from Backend.orchestration import store
from Backend.orchestration.contracts import (
    SUCCESS_JOB_STATUSES,
    TERMINAL_JOB_STATUSES,
    ExecutionMode,
    JobStatus,
    WorkflowStatus,
)
from Backend.orchestration.registry import Operation, WorkflowStep


def steps_for(op: Operation, payload: dict[str, Any], tenant) -> list[WorkflowStep]:
    """A multi-job operation's steps, or the single step every other operation is."""
    if op.workflow:
        steps = op.workflow(payload, tenant)
        keys = [s.key for s in steps]
        if len(set(keys)) != len(keys):
            raise ValueError(f"workflow {op.name} has duplicate step keys")
        for s in steps:
            missing = [d for d in s.depends_on if d not in keys]
            if missing:
                raise ValueError(f"workflow {op.name} step {s.key} depends on unknown {missing}")
        return steps
    return [WorkflowStep(key="main", operation=op.name, payload=payload)]


def create(cur, *, request: dict[str, Any], op: Operation, tenant, payload: dict[str, Any],
           plan: dict[str, Any]) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Create the workflow and all its jobs inside the submit transaction.

    `plan` carries what admission decided: priority, gate priority/rank, SLO
    class, per-step profiles and version snapshots, the throttle delay, and the
    dedupe key. Root steps of a detached workflow are queued (outbox row);
    a root step of an attached one is left CREATED for the request's own thread.
    """
    from Backend.orchestration import registry

    steps = steps_for(op, payload, tenant)
    workflow = store.insert_workflow(cur, request_id=request["id"], tenant=tenant, operation=op.name,
                                     total_steps=len(steps))
    jobs = []
    for step in steps:
        step_op = registry.get(step.operation)
        root = not step.depends_on
        # A single-step operation runs however it was declared. A multi-step
        # workflow is background work by nature: every step is detached, and the
        # UI follows the workflow's events.
        mode = op.mode if len(steps) == 1 else ExecutionMode.DETACHED
        status = JobStatus.QUEUED if root and mode is ExecutionMode.DETACHED else JobStatus.CREATED
        step_payload = step.payload if op.workflow else payload
        profile = plan["profiles"].get(step.key) or step_op.profile_for(step_payload)
        ttl = step_op.queue_ttl_s
        job = store.insert_job(
            cur, workflow_id=workflow["id"], request_id=request["id"], tenant=tenant, operation=step.operation,
            step_key=step.key, depends_on=step.depends_on, queue_class=step_op.queue_class.value,
            mode=mode.value, priority_class=plan["priority_class"], gate_priority=plan["gate_priority_for"](step_op),
            gate_rank=plan["gate_rank"], slo_class=(step_op.slo_class if op.workflow else op.slo_class).value,
            resource_profile=profile.as_dict(), version_snapshot=plan["snapshots"].get(step.key, {}),
            payload=step_payload, status=status.value, max_attempts=step_op.max_attempts,
            expires_at=store.now() + timedelta(seconds=ttl) if mode is ExecutionMode.DETACHED else None,
            dedupe_key=plan.get("dedupe_key") if len(steps) == 1 else None,
        )
        if status is JobStatus.QUEUED:
            store.insert_outbox(cur, job_id=job["id"], queue_class=job["queue_class"],
                                delay_s=plan.get("throttle_s", 0.0))
        jobs.append(job)
    cur.execute("UPDATE orch_workflows SET status = 'running', started_at = NOW(), current_step = %s, "
                "updated_at = NOW() WHERE id = %s", [steps[0].key, workflow["id"]])
    return workflow, jobs


def on_job_finished(cur, job: dict[str, Any], status: JobStatus, result: dict[str, Any] | None) -> None:
    """Advance the job's workflow. Runs in the finishing transaction."""
    jobs = store.jobs_for_workflow(job["workflow_id"], cur)
    by_key = {j["step_key"]: j for j in jobs}
    # The finishing job's own row may not reflect this transaction's update yet
    # in the dict we were handed; trust the status we were told.
    by_key[job["step_key"]] = {**by_key.get(job["step_key"], job), "status": status.value, "result": result}

    succeeded = {k for k, j in by_key.items() if j["status"] in {s.value for s in SUCCESS_JOB_STATUSES}}
    dead = {k for k, j in by_key.items()
            if j["status"] in {s.value for s in TERMINAL_JOB_STATUSES} and k not in succeeded}

    # Skip whatever can no longer run, transitively.
    changed = True
    while changed:
        changed = False
        for key, j in by_key.items():
            if j["status"] == JobStatus.CREATED.value and any(d in dead for d in (j["depends_on"] or [])):
                cur.execute(
                    "UPDATE orch_jobs SET status = 'cancelled', error_code = 'cancelled', "
                    "error_detail = %s, finished_at = NOW(), updated_at = NOW() WHERE id = %s AND status = 'created'",
                    [f"skipped: a step it depends on did not complete", j["id"]],
                )
                j["status"] = JobStatus.CANCELLED.value
                dead.add(key)
                changed = True

    # Release what is now runnable.
    for key, j in by_key.items():
        deps = j["depends_on"] or []
        if j["status"] == JobStatus.CREATED.value and deps and all(d in succeeded for d in deps):
            inputs = {d: by_key[d].get("result") for d in deps}
            cur.execute(
                """
                UPDATE orch_jobs SET status = 'queued', queued_at = NOW(), execution_mode = 'detached',
                       payload = payload || %s, updated_at = NOW()
                WHERE id = %s AND status = 'created'
                """,
                [as_jsonb(to_jsonable({"inputs": inputs})), j["id"]],
            )
            store.insert_outbox(cur, job_id=j["id"], queue_class=j["queue_class"])
            j["status"] = JobStatus.QUEUED.value

    total = len(by_key)
    terminal = [j for j in by_key.values() if j["status"] in {s.value for s in TERMINAL_JOB_STATUSES}]
    done = sum(1 for j in by_key.values() if j["status"] in {s.value for s in SUCCESS_JOB_STATUSES})
    failed = len(terminal) - done
    running = [k for k, j in by_key.items() if j["status"] not in {s.value for s in TERMINAL_JOB_STATUSES}]
    progress = {"total": total, "done": done, "failed": failed, "active": running}

    if len(terminal) == total:
        if done == total:
            wf_status = WorkflowStatus.SUCCEEDED
        elif done > 0:
            wf_status = WorkflowStatus.PARTIALLY_FAILED
        elif _all_cancelled(by_key):
            wf_status = WorkflowStatus.CANCELLED
        else:
            wf_status = WorkflowStatus.FAILED
        final_result = {k: j.get("result") for k, j in by_key.items() if k in succeeded}
        error = next((j for j in by_key.values() if j["status"] not in {s.value for s in SUCCESS_JOB_STATUSES}
                      and j.get("error_code") and j["error_code"] != "cancelled"), None)
        cur.execute(
            """
            UPDATE orch_workflows SET status = %s, progress = %s, result = %s, current_step = NULL,
                   error_code = %s, error_detail = %s, finished_at = NOW(), updated_at = NOW()
            WHERE id = %s
            """,
            [wf_status.value, as_jsonb(progress), as_jsonb(to_jsonable(final_result)),
             (error or {}).get("error_code"), (error or {}).get("error_detail"), job["workflow_id"]],
        )
        cur.execute(
            "UPDATE orch_requests SET status = %s, response = %s, updated_at = NOW() WHERE workflow_id = %s",
            ["completed" if wf_status in (WorkflowStatus.SUCCEEDED, WorkflowStatus.PARTIALLY_FAILED)
             else "cancelled" if wf_status is WorkflowStatus.CANCELLED else "failed",
             as_jsonb(to_jsonable({"workflow_status": wf_status.value, "result": final_result})),
             job["workflow_id"]],
        )
    else:
        cur.execute("UPDATE orch_workflows SET progress = %s, current_step = %s, updated_at = NOW() WHERE id = %s",
                    [as_jsonb(progress), running[0] if running else None, job["workflow_id"]])


def _all_cancelled(by_key: dict[str, dict[str, Any]]) -> bool:
    return all(j["status"] == JobStatus.CANCELLED.value for j in by_key.values())


def cancel(workflow_id: int, reason: str) -> int:
    """Cancel every job still active in a workflow. Returns how many were flagged."""
    from Backend.orchestration import runtime

    jobs = store.jobs_for_workflow(workflow_id)
    count = 0
    for j in jobs:
        if j["status"] in ("created", "queued", "running", "retrying"):
            if j["status"] == "created":
                with db_cursor(commit=True) as cur:
                    cur.execute(
                        "UPDATE orch_jobs SET status = 'cancelled', cancel_requested = TRUE, cancel_reason = %s, "
                        "error_code = 'cancelled', error_detail = %s, finished_at = NOW(), updated_at = NOW() "
                        "WHERE id = %s AND status = 'created'",
                        [reason, reason, j["id"]],
                    )
                count += 1
                continue
            if store.request_cancel(j["id"], reason):
                runtime.cancel_in_process(j["id"], reason)
                count += 1
    # A workflow whose remaining jobs were all waiting is finished by that.
    remaining = [j for j in store.jobs_for_workflow(workflow_id) if j["status"] in ("running", "committing")]
    if not remaining:
        with db_cursor(commit=True) as cur:
            jobs = store.jobs_for_workflow(workflow_id, cur)
            last = jobs[-1]
            on_job_finished(cur, last, JobStatus(last["status"]), last.get("result"))
    return count
