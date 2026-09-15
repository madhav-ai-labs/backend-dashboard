"""`system.*` — diagnostic operations for the check suites and the recovery drill.

Real operations on the real path — admission, quotas, queues, pools, leases,
cancellation, commits, workflows — with a scripted body instead of a feature, so
every orchestration guarantee can be exercised without a model or a corpus.
Owner/admin only. Their one domain write goes to `orch_drill_writes`.

Payload (all optional):

    sleep_s          work for this long, checkpointing as it goes
    tokens           emit this many tokens (token_delay_s apart)
    use_model        stream `tokens` from the real model path (the adapter) instead
    fail             raise this error code…
    fail_attempts    …only while the attempt number is ≤ this
    write            commit a row to orch_drill_writes (after before_commit)
    note             text for that row
    result           echoed back in the result
    version          a value the `system.versioned` stale probe reads
"""
from __future__ import annotations

import time
from typing import Any

from Backend.db import execute
from Backend.orchestration import registry
from Backend.orchestration.contracts import (
    DegradationLevel,
    ExecutionMode,
    GroundingKind,
    JobStatus,
    OrchestrationError,
    PriorityClass,
    QueueClass,
    ResourceProfile,
    SLOClass,
    StalePolicy,
)
from Backend.orchestration.registry import Operation, WorkflowStep
from Backend.orchestration.runtime import ExecutorResult, JobContext


def _authorize(tenant, payload: dict[str, Any]) -> None:
    from Backend.orchestration.control_plane import require_admin

    require_admin(tenant)


def _run(ctx: JobContext) -> ExecutorResult:
    p = ctx.payload
    ctx.stage("started", attempt=ctx.job["attempts"])
    fail = p.get("fail")
    if fail and ctx.job["attempts"] <= int(p.get("fail_attempts", 10**6)):
        raise OrchestrationError(fail, f"diagnostic failure on attempt {ctx.job['attempts']}")

    deadline = time.monotonic() + float(p.get("sleep_s") or 0)
    while time.monotonic() < deadline:
        ctx.checkpoint()
        time.sleep(min(0.05, max(0.0, deadline - time.monotonic())))

    text: list[str] = []
    tokens = int(p.get("tokens") or 0)
    if tokens and p.get("use_model"):
        from Backend.llm.adapter import stream_llm_completion

        for token in stream_llm_completion(p.get("prompt") or "diagnostic", style="brief", max_tokens=tokens):
            ctx.token(token)
            text.append(token)
    else:
        for i in range(tokens):
            time.sleep(float(p.get("token_delay_s") or 0.02))
            token = f"t{i} "
            ctx.token(token)
            text.append(token)

    if p.get("degrade"):
        ctx.degrade(DegradationLevel(int(p["degrade"])), "diagnostic degradation")

    ref = None
    if p.get("write"):
        ctx.stage("committing")
        ctx.before_commit()
        rows = execute(
            "INSERT INTO orch_drill_writes (organization_id, job_uid, note) VALUES (%s, %s, %s) RETURNING id",
            [ctx.tenant.organization_id, ctx.job_uid, p.get("note")],
        )
        ref = {"type": "drill_write", "id": rows[0]["id"]}
    return ExecutorResult(
        status=JobStatus.SUCCEEDED,
        result={"text": "".join(text), "echo": p.get("result"), "inputs": p.get("inputs"), "attempt": ctx.job["attempts"],
                "refreshed": bool(p.get("refreshed")), "model": ctx.model_used},
        result_ref=ref,
    )


_COMMON = dict(feature="system", authorize=_authorize, admin_only=True, executor=_run,
               ladder=(DegradationLevel.FULL, DegradationLevel.CONTROLLED_FAILURE))

registry.register(Operation(name="system.fast", queue_class=QueueClass.FAST, mode=ExecutionMode.DETACHED,
                            slo_class=SLOClass.BACKGROUND, priority_class=PriorityClass.BACKGROUND,
                            timeout_s=120.0, max_attempts=3, **_COMMON))
registry.register(Operation(name="system.attached", queue_class=QueueClass.AI, mode=ExecutionMode.ATTACHED,
                            slo_class=SLOClass.ATTACHED_AI, priority_class=PriorityClass.NORMAL,
                            grounding=GroundingKind.GENERATIVE, timeout_s=120.0, max_attempts=1,
                            resource_profile=ResourceProfile(cpu=0.2, gpu=1, vram_gb=5.5, llm_tokens_est=200,
                                                             estimated_duration_s=5.0),
                            **_COMMON))
registry.register(Operation(name="system.ai", queue_class=QueueClass.AI, mode=ExecutionMode.DETACHED,
                            slo_class=SLOClass.BACKGROUND, priority_class=PriorityClass.BACKGROUND,
                            grounding=GroundingKind.GENERATIVE, timeout_s=120.0, max_attempts=3,
                            resource_profile=ResourceProfile(cpu=0.2, gpu=1, vram_gb=5.5, llm_tokens_est=200,
                                                             estimated_duration_s=5.0),
                            **_COMMON))
registry.register(Operation(name="system.heavy", queue_class=QueueClass.HEAVY, mode=ExecutionMode.DETACHED,
                            slo_class=SLOClass.BACKGROUND, priority_class=PriorityClass.BACKGROUND,
                            timeout_s=120.0, max_attempts=3,
                            resource_profile=ResourceProfile(cpu=1.0, heavy_db_slots=1, estimated_duration_s=10.0),
                            **_COMMON))


# --- a stale-policy probe: the "version" is a row in orch_drill_writes ------

def _versioned(payload: dict[str, Any], tenant) -> dict[str, Any] | None:
    from Backend.db import fetch_one

    marker = payload.get("marker")
    if not marker:
        return None
    row = fetch_one("SELECT count(*) AS n FROM orch_drill_writes WHERE note = %s AND organization_id = %s",
                    [marker, tenant.organization_id])
    return {"marker": marker, "exists": True, "writes": int((row or {}).get("n") or 0)}


def _register_stale(policy: StalePolicy) -> None:
    from Backend.orchestration import versions

    versions.register_resolver("drill_marker", _versioned)
    registry.register(Operation(
        name=f"system.stale_{policy.value}", queue_class=QueueClass.FAST, mode=ExecutionMode.DETACHED,
        slo_class=SLOClass.BACKGROUND, priority_class=PriorityClass.BACKGROUND, stale_policy=policy,
        version_inputs=("drill_marker",), timeout_s=120.0, max_attempts=3,
        refresh_payload=(lambda payload, tenant: {**payload, "refreshed": True})
        if policy in (StalePolicy.REQUEUE, StalePolicy.UPDATE) else None,
        **_COMMON,
    ))


for _policy in (StalePolicy.CANCEL, StalePolicy.REQUEUE, StalePolicy.UPDATE, StalePolicy.SNAPSHOT):
    _register_stale(_policy)


# --- a workflow: a → (b, c) → d ---------------------------------------------

def _diamond(payload: dict[str, Any], tenant) -> list[WorkflowStep]:
    fail = payload.get("fail_step")
    def step_payload(key: str) -> dict[str, Any]:
        base = {"result": key, "sleep_s": payload.get("sleep_s", 0)}
        if key == fail:
            base.update(fail=payload.get("fail_code", "invalid_input"), fail_attempts=payload.get("fail_attempts", 10**6))
        return base
    return [
        WorkflowStep("a", "system.step", step_payload("a")),
        WorkflowStep("b", "system.step", step_payload("b"), depends_on=("a",)),
        WorkflowStep("c", "system.step", step_payload("c"), depends_on=("a",)),
        WorkflowStep("d", "system.step", step_payload("d"), depends_on=("b", "c")),
    ]


registry.register(Operation(name="system.step", queue_class=QueueClass.FAST, mode=ExecutionMode.DETACHED,
                            slo_class=SLOClass.BACKGROUND, priority_class=PriorityClass.BACKGROUND, internal=True,
                            timeout_s=120.0, max_attempts=3, **_COMMON))
registry.register(Operation(name="system.workflow", queue_class=QueueClass.FAST, mode=ExecutionMode.DETACHED,
                            slo_class=SLOClass.BACKGROUND, priority_class=PriorityClass.BACKGROUND,
                            feature="system", authorize=_authorize, admin_only=True, workflow=_diamond,
                            timeout_s=120.0, max_attempts=1))
