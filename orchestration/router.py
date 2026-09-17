"""The orchestration API: requests, jobs, workflows, and the operations surface.

    GET  /requests/{id}                   a request and where it went
    GET  /jobs                            the caller's jobs (`ops.view`: everyone's, redacted)
    GET  /jobs/active                     the caller's unfinished job for an operation — "Resume"
    GET  /jobs/{id}                       one job
    GET  /jobs/{id}/events                SSE: replay (Last-Event-ID aware) + live follow — reattach
    POST /jobs/{id}/cancel                the only way to stop a job
    GET  /workflows/{id}                  a workflow and its jobs
    GET  /workflows/{id}/events           SSE: every step's milestones
    POST /workflows/{id}/cancel

    GET  /orchestration/health            dependencies, breakers, pools, external-LLM state
    GET  /orchestration/quotas            usage against every limit
    GET  /orchestration/metrics           (ops.view)
    GET  /orchestration/dlq               (ops.view)
    POST /orchestration/dlq/{id}/replay   (ops.view)
    POST /orchestration/health/probe      (ops.view)
    GET  /orchestration/operations        (ops.view) the registry, as declared
    GET  /orchestration/audit/verify      (audit.view) the audit hash chain

Another person's work is shown to an operator REDACTED: what ran, when and
how it ended, never its payload, result, case or error text.

Replaces the old in-memory `/jobs` module, which nothing called.
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Query, Request

from Backend.db import fetch_one, to_jsonable
from Backend.orchestration import control_plane, events, quotas, recovery, registry, request_manager, store
from Backend.orchestration.contracts import OrchestrationError

router = APIRouter(tags=["Request Orchestration"])

_TERMINAL = {"succeeded", "degraded", "validation_failed", "failed", "cancelled", "expired", "dead_letter"}


_REDACTED_KEEP = ("job_id", "request_id", "workflow_id", "operation", "step", "status", "execution_mode",
                  "queue_class", "priority_class", "attempts", "max_attempts", "cancel_requested",
                  "created_at", "queued_at", "started_at", "finished_at")


def _public_job(row: dict[str, Any], *, include_result: bool = True, redacted: bool = False) -> dict[str, Any]:
    if redacted:
        full = _public_job(row, include_result=False)
        out = {k: full.get(k) for k in _REDACTED_KEEP}
        out["error"] = {"code": row["error_code"], "message": None} if row.get("error_code") else None
        out["redacted"] = True
        return out
    workflow = fetch_one("SELECT workflow_uid::text AS uid FROM orch_workflows WHERE id = %s", [row["workflow_id"]]) or {}
    request = fetch_one("SELECT request_uid::text AS uid FROM orch_requests WHERE id = %s", [row["request_id"]]) or {}
    out = {
        "job_id": str(row["job_uid"]),
        "request_id": request.get("uid"),
        "workflow_id": workflow.get("uid"),
        "operation": row["operation"],
        "step": row["step_key"],
        "status": row["status"],
        "execution_mode": row["execution_mode"],
        "queue_class": row["queue_class"],
        "priority_class": row["priority_class"],
        "attempts": row["attempts"],
        "max_attempts": row["max_attempts"],
        "cancel_requested": row["cancel_requested"],
        "error": {"code": row["error_code"], "message": row["error_detail"]} if row.get("error_code") else None,
        "degradation": row.get("degradation"),
        "validation_status": row.get("validation_status"),
        "stale_decision": row.get("stale_decision"),
        "case_uid": row.get("case_uid"),
        "model": row.get("model_name"),
        "tokens": {"input": row.get("tokens_input"), "output": row.get("tokens_output")},
        "created_at": row.get("created_at"),
        "queued_at": row.get("queued_at"),
        "started_at": row.get("started_at"),
        "finished_at": row.get("finished_at"),
    }
    if include_result and row["status"] in _TERMINAL:
        out["result"] = row.get("result")
    return to_jsonable(out)


# ---------------------------------------------------------------------------
# Requests, jobs, workflows
# ---------------------------------------------------------------------------

@router.get("/requests/{request_uid}")
def get_request(request_uid: str):
    tenant = control_plane.tenant_from_request()
    try:
        row = store.get_request(uid=request_uid)
    except Exception:
        row = None
    seen = request_manager.visibility(tenant, row) if row else None
    if seen is None:
        raise OrchestrationError("not_found", "No such request.")
    redacted = seen == request_manager.REDACTED
    workflow = store.get_workflow(row["workflow_id"]) if row.get("workflow_id") else None
    return to_jsonable({
        "request_id": str(row["request_uid"]),
        "operation": row["operation"],
        "status": row["status"],
        "execution_mode": row["execution_mode"],
        "workflow_id": str(workflow["workflow_uid"]) if workflow else None,
        "jobs": [_public_job(j, include_result=False, redacted=redacted)
                 for j in store.jobs_for_workflow(workflow["id"])] if workflow else [],
        "created_at": row["created_at"],
        "redacted": redacted,
    })


@router.get("/jobs")
def list_jobs(operation: str | None = None, status: str | None = None, mine: bool = True,
              limit: int = Query(default=50, ge=1, le=200)):
    tenant = control_plane.tenant_from_request()
    see_all = (not mine) and control_plane.can_operate(tenant)
    rows = store.list_jobs(organization_id=tenant.organization_id, user_id=None if see_all else tenant.user_id,
                           operation=operation, statuses=[s for s in (status or "").split(",") if s] or None,
                           limit=limit)
    return {"results": [_public_job(r, include_result=False,
                                    redacted=request_manager.visibility(tenant, r) != request_manager.FULL)
                        for r in rows]}


@router.get("/jobs/active")
def active_job(operation: str, artifact_uid: str | None = None, case_uid: str | None = None):
    """What the caller still has running for an operation, so a page can offer "Resume"."""
    key, value = ("artifact_uid", artifact_uid) if artifact_uid else ("case_uid", case_uid) if case_uid else (None, None)
    row = request_manager.active_job(operation, resource_key=key, resource_value=value)
    if not row:
        return {"job": None}
    full = store.get_job(row["id"])
    job = _public_job(full, include_result=False)
    job["partial_output"] = (fetch_one("SELECT partial_output FROM orch_jobs WHERE id = %s", [row["id"]]) or {}).get("partial_output")
    job["payload"] = {k: v for k, v in (full.get("payload") or {}).items() if k in (
        "artifact_uid", "case_uid", "preset", "document_type", "template_key", "instruction", "mode")}
    return {"job": job}


@router.get("/jobs/{job_uid}")
def get_job(job_uid: str):
    row = request_manager.job_for(job_uid, allow_redacted=True)
    return _public_job(row, redacted=row["_visibility"] == request_manager.REDACTED)


@router.get("/jobs/{job_uid}/events")
def job_events(job_uid: str, request: Request, after: int = 0):
    row = request_manager.job_for(job_uid)
    header = request.headers.get("Last-Event-ID") or request.headers.get("last-event-id")
    after_seq = max(after, int(header) if header and header.isdigit() else 0)
    return request_manager.sse_response(events.view_job(row["id"], after_seq=after_seq))


@router.post("/jobs/{job_uid}/cancel")
def cancel_job(job_uid: str):
    return request_manager.cancel(job_uid)


@router.get("/workflows/{workflow_uid}")
def get_workflow(workflow_uid: str):
    row = request_manager.workflow_for(workflow_uid, allow_redacted=True)
    redacted = row["_visibility"] == request_manager.REDACTED
    return to_jsonable({
        "workflow_id": str(row["workflow_uid"]),
        "operation": row["operation"],
        "status": row["status"],
        "progress": row["progress"],
        "current_step": None if redacted else row["current_step"],
        "error": ({"code": row["error_code"], "message": None if redacted else row["error_detail"]}
                  if row.get("error_code") else None),
        "result": row["result"] if row["status"] in ("succeeded", "partially_failed") and not redacted else None,
        "jobs": [_public_job(j, include_result=False, redacted=redacted) for j in store.jobs_for_workflow(row["id"])],
        "created_at": row["created_at"],
        "finished_at": row["finished_at"],
        "redacted": redacted,
    })


@router.get("/workflows/{workflow_uid}/events")
def workflow_events(workflow_uid: str):
    row = request_manager.workflow_for(workflow_uid)
    return request_manager.sse_response(events.view_workflow(row["id"]))


@router.post("/workflows/{workflow_uid}/cancel")
def cancel_workflow(workflow_uid: str):
    return request_manager.cancel_workflow(workflow_uid)


# ---------------------------------------------------------------------------
# Operations surface
# ---------------------------------------------------------------------------

def _admin(capability: str = "ops.view"):
    tenant = control_plane.tenant_from_request()
    control_plane.require_admin(tenant, capability)
    return tenant


@router.get("/orchestration/health")
def health():
    from Backend.llm import governance
    from Backend.llm.scheduler import get_gate
    from Backend.orchestration.breakers import all_breakers
    from Backend.orchestration.health import get_health
    from Backend.orchestration.queues import get_queue
    from Backend.orchestration.resources import get_resources
    from Backend.orchestration.workers import get_supervisor

    tenant = control_plane.tenant_from_request()
    backend = get_queue()
    return to_jsonable({
        "enforced": request_manager.enforced(),
        "dependencies": get_health().snapshot(),
        "breakers": all_breakers(),
        "queue_backend": {"name": backend.name, "depth": {c: backend.depth(c) for c in ("fast", "ai", "heavy")}},
        "workers": get_supervisor().stats(),
        "model_gate": get_gate().stats(),
        "resources": get_resources().stats(),
        "external_llm": governance.status(tenant.organization_id).as_dict(),
    })


@router.get("/orchestration/quotas")
def quota_usage():
    tenant = control_plane.tenant_from_request()
    return {"plan": tenant.plan_type, "limits": quotas.usage(tenant)}


@router.get("/orchestration/metrics")
def metrics(window_minutes: int = Query(default=60, ge=5, le=10080)):
    from Backend.orchestration import metrics as metrics_mod

    tenant = _admin()
    return to_jsonable(metrics_mod.snapshot(tenant.organization_id, window_minutes=window_minutes))


@router.get("/orchestration/dlq")
def dead_letter_queue(limit: int = Query(default=100, ge=1, le=500)):
    tenant = _admin()
    rows = recovery.dead_letters(tenant.organization_id, limit)
    own_context = tenant.system or control_plane.principal_for(tenant).personal_owner
    for row in rows:
        if row.get("user_id") != tenant.user_id and not own_context:
            # Someone else's failed work: what failed, not what it was about.
            row["error_detail"] = None
            row["case_uid"] = None
            row["redacted"] = True
    return {"results": to_jsonable(rows)}


@router.post("/orchestration/dlq/{job_uid}/replay")
def replay(job_uid: str, force: bool = False):
    tenant = _admin()
    return recovery.replay_dead_letter(job_uid, tenant, force=force)


@router.post("/orchestration/health/probe")
def probe():
    from Backend.orchestration.health import get_health

    _admin()
    return {"dependencies": get_health().probe_all()}


@router.get("/orchestration/operations")
def operations():
    _admin()
    return {"operations": [
        {"name": op.name, "feature": op.feature, "queue_class": op.queue_class.value, "mode": op.mode.value,
         "slo_class": op.slo_class.value, "priority_class": op.priority_class.value,
         "grounding": op.grounding.value, "stale_policy": op.stale_policy.value,
         "version_inputs": list(op.version_inputs), "timeout_s": op.timeout_s, "max_attempts": op.max_attempts,
         "hard_requires": list(op.hard_requires), "ladder": [int(level) for level in op.ladder],
         "internal": op.internal, "workflow": op.workflow is not None}
        for op in registry.all_operations()
    ]}


@router.get("/orchestration/audit/verify")
def verify_audit():
    from Backend.orchestration import audit

    tenant = _admin("audit.view")
    return audit.verify_chain(tenant.organization_id)
