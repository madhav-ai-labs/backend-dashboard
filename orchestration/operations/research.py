"""Research Mode and RAG as orchestration operations.

    research.preset          POST /research — one judgment, one preset, archived
    research.refresh_stale   the Refresh-all workflow: one detached job per stale preset
    research.refresh         (internal) one preset regenerated in the background
    rag.answer               POST /rag/answer — case-scoped (delegates to Research
                             Mode, never archived) or corpus-wide
    rag.answer_stream        POST /rag/answer/stream — sectioned, streamed

Each is evidence-grounded: its final job status comes from the validation
contract (`validation.grounded`), so a guard-rejected answer is VALIDATION_FAILED
and a weak one is DEGRADED — never a quiet success. The pipelines themselves are
the existing ones (`research/service.py`, `rag/router.py`), unchanged.
"""
from __future__ import annotations

from typing import Any

from Backend.orchestration import registry, validation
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

_AI_PROFILE = ResourceProfile(cpu=0.5, gpu=1, vram_gb=5.5, llm_tokens_est=2500, db_connections=2,
                              estimated_duration_s=60.0)
_LADDER = (DegradationLevel.FULL, DegradationLevel.FALLBACK_MODEL, DegradationLevel.CACHED_RESULT,
           DegradationLevel.CORE_NON_AI, DegradationLevel.CONTROLLED_FAILURE)


def _validate_research(payload: dict[str, Any], tenant) -> dict[str, Any]:
    from Backend.research.presets import PRESET_IDS, resolve as resolve_preset

    if not (payload.get("query") or "").strip() and not payload.get("preset"):
        raise OrchestrationError("invalid_input", "A query or a preset is required.")
    preset = payload.get("preset")
    if preset and not resolve_preset(preset):
        raise OrchestrationError("invalid_input", f"Unknown preset '{preset}'. Expected one of: {', '.join(PRESET_IDS)}")
    return payload


def _grounded_result(ctx: JobContext, result: dict[str, Any], *, case_uid: str | None) -> ExecutorResult:
    verdict = validation.grounded(result)
    if verdict.degradation:
        ctx.degrade(*verdict.degradation)
    archive = result.get("archive") or {}
    result_id = archive.get("analysis_uid") or ctx.job_uid
    sources = validation.sources(result)
    if case_uid and case_uid not in sources["source_documents"]:
        sources["source_documents"].insert(0, case_uid)
    result = {**result, "job_id": ctx.job_uid}
    if ctx.degradation:
        result["degradation"] = ctx.degradation
    return ExecutorResult(
        status=verdict.status,
        result=result,
        result_ref={"type": "research_analysis" if archive.get("analysis_uid") else "research_answer", "id": result_id},
        validation_status=verdict.validation_status,
        provenance={**sources, "citations": validation.citations(result),
                    "prompt_version": (archive.get("preset_version") or result.get("preset")),
                    "model_version": archive.get("model_version")},
    )


def _research(ctx: JobContext) -> ExecutorResult:
    from Backend.research.service import UnknownPreset, run_research

    p = ctx.payload
    ctx.stage("researching", preset=p.get("preset"))
    try:
        result = run_research(
            p.get("query") or "",
            case_uid=p.get("case_uid"),
            preset_id=p.get("preset"),
            limit=int(p.get("limit") or 10),
            refresh=bool(p.get("refresh")),
            priority=ctx.gate_priority,
            user_id=ctx.tenant.user_id,
            use_archive=p.get("use_archive", True) is not False,
        )
    except UnknownPreset as exc:
        raise OrchestrationError("invalid_input", f"Unknown preset '{exc}'.") from None
    return _grounded_result(ctx, result, case_uid=p.get("case_uid"))


registry.register(Operation(
    name="research.preset", feature="research", queue_class=QueueClass.AI, mode=ExecutionMode.ATTACHED,
    slo_class=SLOClass.ATTACHED_AI, priority_class=PriorityClass.NORMAL, grounding=GroundingKind.EVIDENCE_GROUNDED,
    # The archive labels derived staleness itself: an analysis finishes against the
    # version it read and says which version that was.
    stale_policy=StalePolicy.SNAPSHOT, version_inputs=("case",),
    resource_profile=_AI_PROFILE, timeout_s=600.0, max_attempts=1,
    soft_requires=("ollama", "pgvector"), ladder=_LADDER,
    validate=_validate_research, executor=_research, retrieval_method="preset_hybrid",
))


# --- Refresh-all: a background workflow, not a client-side loop -------------

def _refresh_payload(payload: dict[str, Any], tenant) -> dict[str, Any]:
    return payload  # the rerun reads the case as it is now


registry.register(Operation(
    name="research.refresh", feature="research", queue_class=QueueClass.AI, mode=ExecutionMode.DETACHED,
    slo_class=SLOClass.BACKGROUND, priority_class=PriorityClass.BACKGROUND, grounding=GroundingKind.EVIDENCE_GROUNDED,
    stale_policy=StalePolicy.REQUEUE, version_inputs=("case",), refresh_payload=_refresh_payload,
    resource_profile=_AI_PROFILE, timeout_s=600.0, max_attempts=2, internal=True,
    soft_requires=("ollama", "pgvector"), ladder=_LADDER,
    executor=_research, retrieval_method="preset_hybrid",
))


def _stale_presets(payload: dict[str, Any], tenant) -> list[WorkflowStep]:
    from Backend.research import archive, source_version
    from Backend.research.presets import PRESETS, PRESET_IDS

    case_uid = payload.get("case_uid")
    if not case_uid:
        raise OrchestrationError("invalid_input", "case_uid is required.")
    requested = payload.get("presets")
    if requested:
        unknown = [p for p in requested if p not in PRESET_IDS]
        if unknown:
            raise OrchestrationError("invalid_input", f"Unknown presets: {', '.join(unknown)}")
        presets = [p for p in PRESET_IDS if p in requested]
    else:
        source = source_version.current_source_version(case_uid)
        if source is None:
            raise OrchestrationError("not_found", "Case not found.")
        summary = archive.summary(case_uid, source)
        presets = [e["preset"] for e in summary["presets"] if e.get("state") in ("stale", "critical")]
    if not presets:
        raise OrchestrationError("invalid_input", "Nothing to refresh: every archived analysis is current.")
    # All roots: they queue side by side and the model gate serialises them, so
    # one preset failing never holds up the others.
    return [
        WorkflowStep(key=pid, operation="research.refresh",
                     payload={"query": PRESETS[pid].label, "case_uid": case_uid, "preset": pid, "refresh": True})
        for pid in presets
    ]


registry.register(Operation(
    name="research.refresh_stale", feature="research", queue_class=QueueClass.AI, mode=ExecutionMode.DETACHED,
    slo_class=SLOClass.BACKGROUND, priority_class=PriorityClass.BACKGROUND, grounding=GroundingKind.EVIDENCE_GROUNDED,
    resource_profile=_AI_PROFILE, timeout_s=600.0, max_attempts=1, workflow=_stale_presets,
))


# --- RAG --------------------------------------------------------------------

def _rag(ctx: JobContext) -> ExecutorResult:
    from Backend.rag import router as rag_router

    p = ctx.payload
    ctx.stage("retrieving")
    request = rag_router.RagRequest(**{k: v for k, v in p.items() if k in rag_router.RagRequest.model_fields})
    if request.case_uid:
        from Backend.research.service import run_research

        internal = run_research(request.query, case_uid=request.case_uid, preset_id=request.facet,
                                limit=request.limit, priority=ctx.gate_priority, use_archive=False)
        executed = _grounded_result(ctx, internal, case_uid=request.case_uid)
        executed.result = rag_router.reshape_research(internal) | {"job_id": ctx.job_uid,
                                                                   **({"degradation": ctx.degradation} if ctx.degradation else {})}
        return executed
    result = rag_router.corpus_answer(request)
    verdict = validation.grounded({
        "status": "ok" if (result.get("verification") or {}).get("answer_allowed") else "insufficient_evidence",
        "answer": result.get("answer"), "evidence": result.get("evidence"), "verification": result.get("verification"),
    })
    return ExecutorResult(
        status=verdict.status, result={**result, "job_id": ctx.job_uid},
        result_ref={"type": "rag_answer", "id": ctx.job_uid}, validation_status=verdict.validation_status,
        provenance={**validation.sources(result), "citations": validation.citations(result)},
    )


def _rag_stream(ctx: JobContext) -> ExecutorResult:
    from Backend.rag import router as rag_router

    request = rag_router.RagRequest(**{k: v for k, v in ctx.payload.items() if k in rag_router.RagRequest.model_fields})
    status = "complete"
    for event, data in rag_router.stream_frames(request):
        if event == "token":
            ctx.token(data["content"], section=data.get("section"))
        elif event == "done":
            status = data.get("status", "complete")
            ctx.emit("done", data)
        elif event == "meta":
            ctx.emit("meta", {**data, "job_id": ctx.job_uid})
        else:
            ctx.emit(event, data)
    return ExecutorResult(
        status=JobStatus.SUCCEEDED if status == "complete" else JobStatus.DEGRADED,
        result={"status": status}, emit_done=False,
    )


def _validate_query(payload: dict[str, Any], tenant) -> dict[str, Any]:
    if not (payload.get("query") or "").strip():
        raise OrchestrationError("invalid_input", "A query is required.")
    return payload


registry.register(Operation(
    name="rag.answer", feature="rag", queue_class=QueueClass.AI, mode=ExecutionMode.ATTACHED,
    slo_class=SLOClass.ATTACHED_AI, priority_class=PriorityClass.NORMAL, grounding=GroundingKind.EVIDENCE_GROUNDED,
    resource_profile=_AI_PROFILE, timeout_s=600.0, max_attempts=1, soft_requires=("ollama",),
    ladder=(DegradationLevel.FULL, DegradationLevel.FALLBACK_MODEL, DegradationLevel.CORE_NON_AI,
            DegradationLevel.CONTROLLED_FAILURE),
    validate=_validate_query, executor=_rag, retrieval_method="corpus_hybrid",
))
registry.register(Operation(
    name="rag.answer_stream", feature="rag", queue_class=QueueClass.AI, mode=ExecutionMode.ATTACHED,
    slo_class=SLOClass.ATTACHED_AI, priority_class=PriorityClass.NORMAL, grounding=GroundingKind.EVIDENCE_GROUNDED,
    resource_profile=_AI_PROFILE, timeout_s=600.0, max_attempts=1, soft_requires=("ollama",),
    ladder=(DegradationLevel.FULL, DegradationLevel.FALLBACK_MODEL, DegradationLevel.CONTROLLED_FAILURE),
    validate=_validate_query, executor=_rag_stream, retrieval_method="corpus_hybrid",
))
