"""`metadata.*` — Research Mode's self-healing check, as orchestration operations.

Three declarations, one executor, differing only in where on the model gate they
wait:

    metadata.verify         P1  a reviewer pressed Re-verify
    metadata.heal           P2  on demand, after a case was researched
    metadata.heal_backlog   P3  the ingestion-review backlog

Detached AI work, evidence-grounded (every proposal is re-checked against the
judgment's text), keyed exactly-once per case version, REQUEUE when the case
changes under a waiting job. `healing/queue.py` is how the rest of the platform
asks for one.
"""
from __future__ import annotations

from typing import Any

from Backend.config import get_settings
from Backend.llm.scheduler import P1, P2, P3
from Backend.orchestration import registry
from Backend.orchestration.contracts import (
    DegradationLevel,
    ExecutionMode,
    GroundingKind,
    JobStatus,
    PriorityClass,
    QueueClass,
    ResourceProfile,
    SLOClass,
    StalePolicy,
)
from Backend.orchestration.registry import Operation
from Backend.orchestration.runtime import ExecutorResult, JobContext, JobDeferred


def _dedupe(payload: dict[str, Any], tenant) -> str:
    return f"heal:{payload['case_uid']}:{payload['source_content_hash']}:{payload['metadata_hash']}"


def _refresh(payload: dict[str, Any], tenant) -> dict[str, Any]:
    from Backend.research.source_version import current_source_version

    source = current_source_version(payload["case_uid"])
    if not source:
        return payload
    return {**payload, "source_content_hash": source["source_content_hash"], "metadata_hash": source["metadata_hash"],
            "source_version_no": source["version_no"]}


def _validate(payload: dict[str, Any], tenant) -> dict[str, Any]:
    from Backend.orchestration.contracts import OrchestrationError

    missing = [k for k in ("case_uid", "source_content_hash", "metadata_hash") if not payload.get(k)]
    if missing:
        raise OrchestrationError("invalid_input", f"A healing check needs {', '.join(missing)}.")
    return payload


def _run(ctx: JobContext) -> ExecutorResult:
    from Backend.healing import worker
    from Backend.llm.adapter import ModelYielded, generate_background_completion

    job_like = {"case_uid": ctx.payload["case_uid"], "dedupe_key": ctx.job.get("dedupe_key") or _dedupe(ctx.payload, None),
                "priority": ctx.gate_priority, "job_uid": ctx.job_uid}
    ctx.stage("checking", case_uid=ctx.payload["case_uid"])
    try:
        status, result = worker.run_heal_job(job_like, generate=generate_background_completion,
                                             before_commit=ctx.before_commit)
    except ModelYielded as exc:
        raise JobDeferred(str(exc), delay_s=1.0, yielded=True) from None
    except worker.ModelUnavailable as exc:
        disabled = "ENABLE_LLM" in str(exc)
        raise JobDeferred(str(exc), delay_s=worker.MODEL_DISABLED_DEFER_SECONDS if disabled
                          else worker.MODEL_DOWN_PAUSE_SECONDS) from None
    ref = {"type": "heal_check", "id": ctx.job_uid} if result.get("corrections") else None
    return ExecutorResult(
        status=JobStatus.SUCCEEDED,
        result={**result, "heal_status": status},
        result_ref=ref,
        validation_status="evidence_checked" if ref else None,
        provenance={"source_documents": [ctx.payload["case_uid"]], "prompt_version": "metadata_verification"},
    )


def _declare(name: str, gate_priority: int, priority_class: PriorityClass, slo: SLOClass) -> None:
    registry.register(Operation(
        name=name,
        feature="healing",
        queue_class=QueueClass.AI,
        mode=ExecutionMode.DETACHED,
        slo_class=slo,
        priority_class=priority_class,
        gate_priority_override=gate_priority,
        grounding=GroundingKind.EVIDENCE_GROUNDED,
        stale_policy=StalePolicy.REQUEUE,
        version_inputs=("case",),
        refresh_payload=_refresh,
        resource_profile=ResourceProfile(cpu=0.3, gpu=1, vram_gb=5.5, llm_tokens_est=1500, estimated_duration_s=60.0),
        timeout_s=float(get_settings().llm_timeout_seconds) + 120.0,
        max_attempts=int(get_settings().healing_max_attempts),
        queue_ttl_s=90 * 86_400.0,
        soft_requires=("ollama",),
        ladder=(DegradationLevel.FULL, DegradationLevel.FALLBACK_MODEL, DegradationLevel.CONTROLLED_FAILURE),
        validate=_validate,
        executor=_run,
        dedupe_key=_dedupe,
        retrieval_method="opening_and_closing_paragraphs",
    ))


_declare("metadata.verify", P1, PriorityClass.BACKGROUND, SLOClass.BACKGROUND)
_declare("metadata.heal", P2, PriorityClass.BACKGROUND, SLOClass.BACKGROUND)
_declare("metadata.heal_backlog", P3, PriorityClass.BULK, SLOClass.BULK)
