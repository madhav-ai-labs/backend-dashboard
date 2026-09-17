"""The Request Manager — the one door between a feature and expensive execution.

`submit` runs the admission path in this exact order, and nothing reaches a
queue, a worker or a model any other way:

    authenticate → authorize → validate → idempotency → resource feasibility
    → quota → priority → SLO admission → version snapshot
    → ONE transaction: request + workflow + jobs + outbox rows + audit event

A refusal at any step rolls the transaction back — including a rate bucket it
had already debited — and is audited on its own. After the commit:

* an **attached** job starts at once on its own thread. The HTTP response —
  an SSE stream or a blocking JSON body — is a live VIEW of that job. The view
  may disconnect; the job does not notice.
* a **detached** workflow's root jobs are already in the outbox; the relay and
  the pools take it from there, and the caller gets 202 Accepted.

`cancel` is the only way to stop a job. Closing a connection is not a cancel.
"""
from __future__ import annotations

import logging
import os
import queue
import socket
import time
from dataclasses import dataclass, field
from typing import Any, Iterator

from Backend.config import get_settings
from Backend.db import db_cursor, fetch_one
from Backend.orchestration import (
    admission,
    audit,
    control_plane,
    events,
    idempotency,
    priority as priority_mod,
    quotas,
    registry,
    runtime,
    store,
    versions,
    workflow_engine,
)
from Backend.orchestration.contracts import (
    TERMINAL_JOB_STATUSES,
    AuditEventType,
    ExecutionMode,
    GroundingKind,
    JobStatus,
    OrchestrationError,
    TenantContext,
)

log = logging.getLogger("madhav.orchestration.requests")

WORKER_ID = f"{socket.gethostname()}:{os.getpid()}"
_TERMINAL = {s.value for s in TERMINAL_JOB_STATUSES}


def enforced() -> bool:
    """False only when ORCHESTRATION_ENFORCED is switched off (the rollback path)."""
    return bool(get_settings().orchestration_enforced)


@dataclass
class Handle:
    request: dict[str, Any]
    workflow: dict[str, Any]
    jobs: list[dict[str, Any]]
    operation: str
    mode: ExecutionMode
    replayed: bool = False
    #: For a fresh attached job: the bus subscription taken BEFORE the job
    #: started, so the view cannot miss its first frame.
    subscription: queue.Queue | None = field(default=None, repr=False)
    admission: dict[str, Any] = field(default_factory=dict)

    @property
    def job(self) -> dict[str, Any]:
        roots = [j for j in self.jobs if not (j.get("depends_on") or [])]
        return (roots or self.jobs)[0]

    @property
    def job_uid(self) -> str:
        return str(self.job["job_uid"])

    def accepted(self) -> dict[str, Any]:
        """The 202 body for detached work."""
        return {
            "request_id": str(self.request["request_uid"]),
            "workflow_id": str(self.workflow["workflow_uid"]),
            "job_id": self.job_uid,
            "job_ids": [str(j["job_uid"]) for j in self.jobs],
            "operation": self.operation,
            "status": self.job.get("status"),
            "replayed": self.replayed,
            "estimated_wait_s": self.admission.get("estimated_wait_s"),
            "links": {
                "job": f"/jobs/{self.job_uid}",
                "events": f"/jobs/{self.job_uid}/events",
                "workflow": f"/workflows/{self.workflow['workflow_uid']}",
                "cancel": f"/jobs/{self.job_uid}/cancel",
            },
        }


# ---------------------------------------------------------------------------
# Submit
# ---------------------------------------------------------------------------

def _tenant(tenant: TenantContext | None, payload: dict[str, Any]) -> TenantContext:
    if tenant is None:
        try:
            tenant = control_plane.tenant_from_request()
        except Exception as exc:
            if type(exc).__name__ == "NotAuthenticated":
                raise OrchestrationError("permission_denied", "Please sign in to do that.") from None
            raise
    return tenant.with_case(case_uid=payload.get("case_uid") or None, matter_id=_verified_matter(tenant, payload))


def _verified_matter(tenant: TenantContext, payload: dict[str, Any]) -> int | None:
    """The matter this request is about — resolved from the database and only
    if the caller may see it. A client-supplied id is never trusted: the matter
    drives priority (a hearing on its calendar makes work urgent) and is
    recorded on the job."""
    uid = payload.get("matter_uid")
    if not uid or tenant.system:
        return None
    from Backend.authz import engine, resources as res

    matter = res.matter(str(uid))
    if matter is None or matter.org_id != tenant.organization_id:
        return None
    if not engine.authorize(control_plane.principal_for(tenant), "matter.view", matter).allowed:
        return None
    return matter.id


def _replay_handle(op: registry.Operation, request_row: dict[str, Any]) -> Handle:
    request = store.get_request(request_row["id"]) or request_row
    workflow = store.get_workflow(request["workflow_id"]) if request.get("workflow_id") else None
    if not workflow:
        raise OrchestrationError("conflict", "The earlier request with this key did not complete admission.")
    jobs = store.jobs_for_workflow(workflow["id"])
    mode = ExecutionMode(jobs[0]["execution_mode"]) if jobs else op.mode
    return Handle(request, workflow, jobs, op.name, mode, replayed=True)


def _existing_dedupe(cur, dedupe_key: str, *, active_only: bool = False) -> dict[str, Any] | None:
    # The partial unique index guards active jobs; "forever" operations also
    # treat a finished job as the answer, which only this lookup enforces.
    active = " AND status IN ('created', 'queued', 'running', 'committing', 'retrying')" if active_only else ""
    cur.execute(f"SELECT request_id FROM orch_jobs WHERE dedupe_key = %s{active} ORDER BY id DESC LIMIT 1",
                [dedupe_key])
    row = cur.fetchone()
    return dict(row) if row else None


def submit(operation: str, payload: dict[str, Any] | None = None, tenant: TenantContext | None = None, *,
           idempotency_key: str | None = None, start: bool = True,
           gate: tuple[int, int] | None = None) -> Handle:
    """Admit one request. See the module docstring for the order of checks.

    `gate` is a platform-chosen (priority, rank) on the model gate, for server
    code that schedules work itself — the Research loader's tiers. It is never
    taken from a client.
    """
    op = registry.get(operation)
    payload = dict(payload or {})
    if op.internal:
        raise OrchestrationError("invalid_input", f"'{op.name}' is a workflow step and cannot be requested directly.")

    # authenticate
    tenant = _tenant(tenant, payload)
    # authorize (again at execution, §32)
    if op.admin_only:
        control_plane.require_admin(tenant)
    if op.authorize:
        op.authorize(tenant, payload)
    # validate
    if op.validate:
        payload = op.validate(payload, tenant) or payload
    print_ = idempotency.fingerprint({"operation": op.name, "payload": payload})

    try:
        with db_cursor(commit=True) as cur:
            replay = idempotency.check(cur, tenant, op.name, idempotency_key, print_)
            if replay is not None:
                handle_row = replay.request
            else:
                handle_row = None
            if handle_row is None and op.dedupe_key:
                key = op.dedupe_key(payload, tenant)
                existing = _existing_dedupe(cur, key, active_only=op.dedupe_scope == "active") if key else None
                if existing:
                    handle_row = {"id": existing["request_id"]}
            if handle_row is not None:
                cur.connection.commit()
                handle = _replay_handle(op, handle_row)
                return _after_commit(handle, op, start=start)

            from Backend.orchestration.resources import get_resources

            profile = op.profile_for(payload)
            get_resources().feasible(profile)
            models = control_plane.local_models()
            checked = quotas.check(cur, tenant, queue_class=op.queue_class, profile=profile,
                                   model=models[0] if models else None)
            decision = priority_mod.compute(cur, tenant, op, payload)
            if gate is not None:
                decision.pin_gate(*gate)
            admitted = admission.admit(cur, op, decision, profile)

            steps = workflow_engine.steps_for(op, payload, tenant)
            profiles, snapshots = {}, {}
            for step in steps:
                step_op = registry.get(step.operation)
                step_payload = step.payload if op.workflow else payload
                profiles[step.key] = step_op.profile_for(step_payload)
                snapshots[step.key] = versions.snapshot(step_op, step_payload, tenant)

            request = store.insert_request(cur, tenant=tenant, operation=op.name, mode=op.mode.value,
                                           idempotency_key=(idempotency_key or "").strip() or None,
                                           idempotency_scope=idempotency.scope(tenant, op.name) if idempotency_key else None,
                                           fingerprint=print_)
            plan = {
                "profiles": profiles,
                "snapshots": snapshots,
                "priority_class": decision.priority_class.value,
                "gate_priority_for": decision.gate_priority_for,
                "gate_rank": decision.gate_rank,
                "dedupe_key": op.dedupe_key(payload, tenant) if op.dedupe_key else None,
                "throttle_s": admitted.throttle_s,
            }
            workflow, jobs = workflow_engine.create(cur, request=request, op=op, tenant=tenant, payload=payload, plan=plan)
            cur.execute("UPDATE orch_requests SET status = 'accepted', updated_at = NOW() WHERE id = %s", [request["id"]])
            event = (AuditEventType.AI_ANALYSIS_REQUESTED if op.grounding is not GroundingKind.NONE
                     else AuditEventType.REQUEST_SUBMITTED)
            audit.write(cur, event, organization_id=tenant.organization_id, actor_id=tenant.user_id,
                        resource_type="request", resource_id=request["request_uid"], request_id=request["id"],
                        metadata={"operation": op.name, "mode": op.mode.value, "priority": decision.as_dict(),
                                  "admission": admitted.as_dict(), "case_uid": tenant.case_uid,
                                  "quota_checks": len(checked), "steps": [s.key for s in steps]})
        request_full = store.get_request(request["id"]) or request
        handle = Handle(request_full, store.get_workflow(workflow["id"]) or workflow, jobs, op.name,
                        ExecutionMode(jobs[0]["execution_mode"]), admission=admitted.as_dict())
    except OrchestrationError as err:
        if err.code in ("quota_exceeded", "admission_rejected", "dependency_unavailable"):
            audit.record(AuditEventType.QUOTA_EXCEEDED if err.code == "quota_exceeded" else AuditEventType.ADMISSION_REJECTED,
                         organization_id=tenant.organization_id, actor_id=tenant.user_id, resource_type="operation",
                         resource_id=op.name, metadata=err.as_dict())
        raise
    return _after_commit(handle, op, start=start)


def _after_commit(handle: Handle, op: registry.Operation, *, start: bool) -> Handle:
    job = handle.job
    if handle.mode is ExecutionMode.ATTACHED and len(handle.jobs) == 1:
        if job["status"] == JobStatus.CREATED.value and start:
            handle.subscription = events.bus.subscribe(events.job_key(job["id"]))
            runtime.start_thread(job["id"], WORKER_ID)
    else:
        try:
            from Backend.orchestration import workers

            workers.wake()
        except Exception:
            pass
    return handle


# ---------------------------------------------------------------------------
# Views
# ---------------------------------------------------------------------------

def stream(handle: Handle) -> Iterator[str]:
    """SSE for an attached job. Closing it only closes the view."""
    job_id = handle.job["id"]
    if handle.subscription is not None and not handle.replayed:
        return events.view_job(job_id, subscription=handle.subscription, replay=False)
    return events.view_job(job_id, replay=True)


def await_job(job_id: int, timeout_s: float) -> dict[str, Any]:
    """Wait for a job to reach a terminal state — in this process or any other."""
    deadline = time.monotonic() + timeout_s
    event = runtime.completion_event(job_id)
    while True:
        row = store.get_job(job_id) or {}
        if row.get("status") in _TERMINAL:
            found = runtime.outcome(job_id)
            if found and found.get("status") == row["status"]:
                return found
            error = {"code": row.get("error_code"), "message": row.get("error_detail")} if row.get("error_code") else None
            return {"status": row["status"], "result": row.get("result"), "error": error,
                    "degradation": row.get("degradation"), "validation_status": row.get("validation_status")}
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return {"status": row.get("status"), "pending": True}
        event.wait(min(1.0, remaining))


def run(operation: str, payload: dict[str, Any] | None = None, tenant: TenantContext | None = None, *,
        idempotency_key: str | None = None) -> tuple[Handle, dict[str, Any]]:
    """Submit and wait: the blocking endpoints' path. Raises the job's classified error."""
    handle = submit(operation, payload, tenant, idempotency_key=idempotency_key)
    if handle.subscription is not None:
        events.bus.unsubscribe(events.job_key(handle.job["id"]), handle.subscription)
        handle.subscription = None
    op = registry.get(operation)
    if handle.mode is not ExecutionMode.ATTACHED:
        return handle, {"status": "accepted", **handle.accepted()}
    outcome = await_job(handle.job["id"], op.timeout_s + 30.0)
    if outcome.get("pending"):
        return handle, {"status": "accepted", **handle.accepted()}
    status = outcome.get("status")
    if status in (JobStatus.SUCCEEDED.value, JobStatus.DEGRADED.value, JobStatus.VALIDATION_FAILED.value):
        return handle, outcome
    error = outcome.get("error") or {}
    code = error.get("code") if error.get("code") in _codes() else "internal"
    raise OrchestrationError(code, error.get("message"), retry_after_s=error.get("retry_after_s"),
                             data={k: v for k, v in error.items() if k not in ("code", "message", "retry_after_s")})


def _codes() -> set[str]:
    from Backend.orchestration.contracts import ERRORS

    return set(ERRORS)


# ---------------------------------------------------------------------------
# Access and cancellation
# ---------------------------------------------------------------------------

FULL = "full"
REDACTED = "redacted"


def visibility(tenant: TenantContext, row: dict[str, Any]) -> str | None:
    """How much of a request/workflow/job row the caller may see.

    full       the caller's own work (or the platform's, for the platform)
    redacted   someone else's work in this context, for holders of `ops.view`:
               operation, status and timings — never payload, result, case or
               error text, which carry the content of work the operator may
               not be allowed to read
    None       nothing (answered exactly like "no such job")
    """
    if int(row["organization_id"]) != tenant.organization_id:
        return None
    if tenant.system:
        return FULL
    if row.get("user_id") is not None and row.get("user_id") == tenant.user_id:
        return FULL
    principal = control_plane.principal_for(tenant)
    if principal.personal_owner:
        # Everything recorded in a Personal context is its owner's.
        return FULL
    if control_plane.can_operate(tenant):
        return REDACTED
    return None


def _can_see(tenant: TenantContext, row: dict[str, Any]) -> bool:
    return visibility(tenant, row) == FULL


def job_for(job_uid: str, tenant: TenantContext | None = None, *, allow_redacted: bool = False) -> dict[str, Any]:
    tenant = tenant or control_plane.tenant_from_request()
    try:
        row = store.get_job(uid=job_uid)
    except Exception:
        row = None
    seen = visibility(tenant, row) if row else None
    if seen is None or (seen == REDACTED and not allow_redacted):
        # The same answer for "no such job" and "not yours" (§32).
        raise OrchestrationError("not_found", "No such job.")
    return {**row, "_visibility": seen}


def workflow_for(workflow_uid: str, tenant: TenantContext | None = None, *,
                 allow_redacted: bool = False) -> dict[str, Any]:
    tenant = tenant or control_plane.tenant_from_request()
    try:
        row = store.get_workflow(uid=workflow_uid)
    except Exception:
        row = None
    seen = visibility(tenant, row) if row else None
    if seen is None or (seen == REDACTED and not allow_redacted):
        raise OrchestrationError("not_found", "No such workflow.")
    return {**row, "_visibility": seen}


def cancel(job_uid: str, tenant: TenantContext | None = None, *, reason: str = "cancelled by the user") -> dict[str, Any]:
    tenant = tenant or control_plane.tenant_from_request()
    # An operator with `ops.view` may stop someone else's job without seeing it.
    row = job_for(job_uid, tenant, allow_redacted=True)
    if row["status"] in _TERMINAL:
        return {"job_id": job_uid, "status": row["status"], "cancelled": row["status"] == "cancelled"}
    if row["status"] == JobStatus.COMMITTING.value:
        return {"job_id": job_uid, "status": "committing", "cancelled": False,
                "message": "This was already being saved and can no longer be stopped."}
    flagged = store.request_cancel(row["id"], reason)
    if flagged is None:
        fresh = store.get_job(row["id"]) or row
        return {"job_id": job_uid, "status": fresh["status"], "cancelled": fresh["status"] == "cancelled"}
    if flagged["status"] == JobStatus.CANCELLED.value:
        # Never started: nothing will run, so finish its bookkeeping here.
        with db_cursor(commit=True) as cur:
            audit.write(cur, AuditEventType.JOB_CANCELLED, organization_id=tenant.organization_id,
                        actor_id=tenant.user_id, resource_type="job", resource_id=job_uid, job_id=row["id"],
                        metadata={"operation": row["operation"], "reason": reason, "while": row["status"]})
            workflow_engine.on_job_finished(cur, row, JobStatus.CANCELLED, None)
        events.JobEmitter(row["id"], row["workflow_id"], job_uid).emit(
            "error", {"code": "cancelled", "message": reason})
        events.bus.close(events.job_key(row["id"]))
        return {"job_id": job_uid, "status": "cancelled", "cancelled": True}
    runtime.cancel_in_process(row["id"], reason)
    return {"job_id": job_uid, "status": "cancelling", "cancelled": True}


def cancel_workflow(workflow_uid: str, tenant: TenantContext | None = None, *,
                    reason: str = "cancelled by the user") -> dict[str, Any]:
    row = workflow_for(workflow_uid, tenant, allow_redacted=True)
    count = workflow_engine.cancel(row["id"], reason)
    return {"workflow_id": workflow_uid, "cancelled_jobs": count}


def active_job(operation: str, tenant: TenantContext | None = None, *, resource_key: str | None = None,
               resource_value: str | None = None) -> dict[str, Any] | None:
    """The caller's most recent unfinished job for an operation — what "Resume" reattaches to."""
    tenant = tenant or control_plane.tenant_from_request()
    params: list[Any] = [tenant.organization_id, operation]
    where = "organization_id = %s AND operation = %s AND status IN ('created','queued','running','committing','retrying')"
    if tenant.user_id is not None:
        where += " AND user_id = %s"
        params.append(tenant.user_id)
    if resource_key and resource_value:
        where += " AND payload ->> %s = %s"
        params.extend([resource_key, resource_value])
    return fetch_one(f"SELECT id, job_uid::text AS job_uid, operation, status, payload, created_at "
                     f"FROM orch_jobs WHERE {where} ORDER BY id DESC LIMIT 1", params)


# ---------------------------------------------------------------------------
# HTTP helpers — the shapes every migrated endpoint answers with
# ---------------------------------------------------------------------------

def error_response(err: OrchestrationError):
    from fastapi.responses import JSONResponse

    headers = {}
    if err.retry_after_s is not None:
        headers["Retry-After"] = str(max(1, int(round(err.retry_after_s))))
    return JSONResponse(status_code=err.spec.http_status, content={"detail": err.detail, "error": err.as_dict()},
                        headers=headers)


def accepted_response(handle: Handle):
    from fastapi.responses import JSONResponse

    return JSONResponse(status_code=202, content=handle.accepted(),
                        headers={"Location": f"/jobs/{handle.job_uid}"})


def sse_response(frames: Iterator[str]):
    from fastapi.responses import StreamingResponse

    return StreamingResponse(frames, media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


def idempotency_key_from(request) -> str | None:
    if request is None:
        return None
    return request.headers.get("Idempotency-Key") or request.headers.get("idempotency-key")

