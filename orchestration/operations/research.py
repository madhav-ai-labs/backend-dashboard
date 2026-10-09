"""Research Mode and RAG as orchestration operations.

    research.preset          POST /research — one judgment, one preset, archived
    research.generate        the Research loader's job: one preset generated in the
                             background (tiered prefetch, a click, a refresh)
    rag.answer               POST /rag/answer — case-scoped (delegates to Research
                             Mode, never archived) or corpus-wide
    rag.answer_stream        POST /rag/answer/stream — sectioned, streamed
    study.answer             POST /study/answer/stream — one question explained from
                             the judgments, streamed; a committed answer is kept
                             as a `study` session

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
from Backend.orchestration.registry import Operation
from Backend.orchestration.runtime import ExecutorResult, JobContext

_AI_PROFILE = ResourceProfile(cpu=0.5, gpu=1, vram_gb=5.5, llm_tokens_est=2500, db_connections=2,
                              estimated_duration_s=60.0)
_LADDER = (DegradationLevel.FULL, DegradationLevel.FALLBACK_MODEL, DegradationLevel.CACHED_RESULT,
           DegradationLevel.CORE_NON_AI, DegradationLevel.CONTROLLED_FAILURE)


def _authorize_corpus_for(allowance: str):
    """The corpus is public, but spending a model slot on it is still work.

    Admission checked who the caller is; this checks whether they may work in
    the context at all — an inactive account, a suspended seat or a lapsed
    membership gets no generation — and whether the context's plan includes
    this surface (`allowance`). Platform prefetch runs as the system tenant and
    has no membership or plan to weigh; the requester who triggered it is
    authorized where the job is submitted (`research/loader.py`).
    """

    def _authorize(tenant, payload: dict[str, Any]) -> None:
        from Backend.authz import entitlements, guard
        from Backend.orchestration import control_plane

        if tenant.system:
            return
        principal = control_plane.principal_for(tenant)
        guard.require_active_principal(principal)
        entitlements.require_allowance(allowance, who=principal)

    return _authorize


_authorize_research = _authorize_corpus_for("research_presets")
_authorize_rag = _authorize_corpus_for("rag_corpus")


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
    validate=_validate_research, authorize=_authorize_research, executor=_research,
    retrieval_method="preset_hybrid",
))


# --- The Research loader: one preset, generated in the background -----------

def _validate_generate(payload: dict[str, Any], tenant) -> dict[str, Any]:
    from Backend.research.presets import resolve as resolve_preset

    preset = resolve_preset(payload.get("preset"))
    if not preset or not payload.get("case_uid"):
        raise OrchestrationError("invalid_input", "research.generate needs a case_uid and a known preset.")
    return {**payload, "preset": preset.id}


def generate_dedupe_key(case_uid: str, preset: str) -> str:
    return f"research:{case_uid}:{preset}"


#: How long a background generation waits before trying a model that was unreachable.
MODEL_OUTAGE_RETRY_S = 60.0


def _generate_preset(ctx: JobContext) -> ExecutorResult:
    """One preset of one judgment, through the unchanged Research pipeline.

    resolver → preset query → retrieval with the hard case_uid filter → LLM →
    guard → archive commit. The archive row is the artifact; the job's result is
    only the outcome, so the analysis is never stored twice.
    """
    from Backend.orchestration.runtime import JobDeferred
    from Backend.research.presets import PRESETS
    from Backend.research.service import run_research

    p = ctx.payload
    preset = PRESETS[p["preset"]]
    case_uid = p["case_uid"]
    from Backend.llm.adapter import ModelYielded

    ctx.stage("preparing", preset=preset.id)
    try:
        result = run_research(
            preset.label, case_uid=case_uid, preset_id=preset.id, refresh=bool(p.get("refresh")),
            priority=ctx.gate_priority, user_id=p.get("requested_by") or ctx.tenant.user_id,
        )
    except ModelYielded as exc:
        # A lawyer's request needed the model. Back to the queue, attempt refunded;
        # the archive claim was already released, so nothing half-done remains.
        raise JobDeferred(str(exc), yielded=True) from None
    how = (result.get("diagnostics") or {}).get("archive")
    archived = result.get("archive") or {}
    base = {"preset": preset.id, "case_uid": case_uid, "job_id": ctx.job_uid}

    if result.get("status") == "ok" and how == "generated":
        executed = _grounded_result(ctx, result, case_uid=case_uid)
        executed.result = {**base, "outcome": "committed", "analysis_version": archived.get("analysis_version")}
        return executed
    if result.get("status") == "ok" and how in ("hit", "waited"):
        # Someone else's generation landed first (a blocking request holding the
        # claim). Nothing to do, and nothing was spent.
        return ExecutorResult(status=JobStatus.SUCCEEDED, validation_status=validation.VERIFIED,
                              result={**base, "outcome": "already_current",
                                      "analysis_version": archived.get("analysis_version")})

    cause = (result.get("refresh") or {}).get("cause") or result.get("cause") or "rejected"
    background = ctx.gate_priority > 0
    if cause == "busy":
        raise JobDeferred("another generation of this preset holds the claim", delay_s=5.0)
    if cause == "model_unavailable":
        if background:
            # Wait the outage out rather than spend retries against a model that is not there.
            raise JobDeferred("the model is unavailable", delay_s=MODEL_OUTAGE_RETRY_S)
        raise OrchestrationError("dependency_unavailable", "The analysis model is unavailable.", retry_after_s=30.0)
    if cause == "llm_disabled":
        raise OrchestrationError("dependency_unavailable", "Answer generation is disabled on this backend.")
    if cause == "no_evidence":
        # An honest answer: this judgment has no material for this preset.
        return ExecutorResult(status=JobStatus.SUCCEEDED, validation_status=validation.INSUFFICIENT,
                              result={**base, "outcome": "no_evidence"})
    return ExecutorResult(status=JobStatus.VALIDATION_FAILED, validation_status=validation.REJECTED,
                          result={**base, "outcome": "rejected",
                                  "message": "The analysis could not be supported by the judgment's text."})


registry.register(Operation(
    name="research.generate", feature="research", queue_class=QueueClass.AI, mode=ExecutionMode.DETACHED,
    slo_class=SLOClass.BACKGROUND, priority_class=PriorityClass.BACKGROUND, grounding=GroundingKind.EVIDENCE_GROUNDED,
    # The archive labels derived staleness itself (see research.preset).
    stale_policy=StalePolicy.SNAPSHOT, version_inputs=("case",),
    resource_profile=_AI_PROFILE, timeout_s=900.0, max_attempts=2, queue_ttl_s=6 * 3600.0,
    soft_requires=("ollama", "pgvector"), ladder=_LADDER,
    validate=_validate_generate, authorize=_authorize_research, executor=_generate_preset,
    retrieval_method="preset_hybrid",
    # One active generation per (case, preset); once it finishes the preset may be
    # generated again — a refresh, or a retry after a failure.
    dedupe_key=lambda payload, tenant: generate_dedupe_key(payload["case_uid"], payload["preset"]),
    dedupe_scope="active",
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


def _study(ctx: JobContext) -> ExecutorResult:
    """One study question. The pipeline reports its own stages and streams its
    own tokens through this job (`study/service.py`); what is decided here is
    what the job's outcome is, and whether anything is kept."""
    from Backend.study import service as study

    p = ctx.payload
    internal = study.answer_question(p["question"], p.get("template"), priority=ctx.gate_priority)
    executed = _grounded_result(ctx, internal, case_uid=(internal.get("diagnostics") or {}).get("case_uid"))
    presented = study.present(p["question"], internal, job_id=ctx.job_uid,
                              **({"degradation": ctx.degradation} if ctx.degradation else {}))
    if internal["status"] == "ok" and executed.status is not JobStatus.VALIDATION_FAILED:
        # The commit point. A Stop pressed before this wins, and then no session
        # exists; after it the answer is kept and the cancel is refused.
        ctx.before_commit()
        presented["session_uid"] = study.record(p["question"], presented, job_id=ctx.job_uid)
        executed.result_ref = {"type": "study_answer", "id": presented["session_uid"]}
    else:
        executed.result_ref = {"type": "study_answer", "id": ctx.job_uid}
    executed.result = presented
    executed.provenance = {**(executed.provenance or {}),
                           "prompt_version": (internal.get("diagnostics") or {}).get("template_version")}
    return executed


def _validate_study(payload: dict[str, Any], tenant) -> dict[str, Any]:
    from Backend.study.templates import TEMPLATE_IDS

    if not (payload.get("question") or "").strip():
        raise OrchestrationError("invalid_input", "A question is required.")
    template = payload.get("template")
    if template and template not in TEMPLATE_IDS:
        raise OrchestrationError("invalid_input", f"Unknown template '{template}'. Expected one of: {', '.join(TEMPLATE_IDS)}")
    return payload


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
    validate=_validate_query, authorize=_authorize_rag, executor=_rag,
    retrieval_method="corpus_hybrid",
))
registry.register(Operation(
    name="rag.answer_stream", feature="rag", queue_class=QueueClass.AI, mode=ExecutionMode.ATTACHED,
    slo_class=SLOClass.ATTACHED_AI, priority_class=PriorityClass.NORMAL, grounding=GroundingKind.EVIDENCE_GROUNDED,
    resource_profile=_AI_PROFILE, timeout_s=600.0, max_attempts=1, soft_requires=("ollama",),
    ladder=(DegradationLevel.FULL, DegradationLevel.FALLBACK_MODEL, DegradationLevel.CONTROLLED_FAILURE),
    validate=_validate_query, authorize=_authorize_rag, executor=_rag_stream,
    retrieval_method="corpus_hybrid",
))
# Study Mode spends what a corpus answer spends — a model slot on public
# judgments — so it is admitted under the same plan allowance, not a new one.
# CORE_NON_AI is on the ladder because a study question with no model still has
# something true to return: the passages.
registry.register(Operation(
    name="study.answer", feature="study", queue_class=QueueClass.AI, mode=ExecutionMode.ATTACHED,
    slo_class=SLOClass.ATTACHED_AI, priority_class=PriorityClass.NORMAL, grounding=GroundingKind.EVIDENCE_GROUNDED,
    resource_profile=_AI_PROFILE, timeout_s=600.0, max_attempts=1, soft_requires=("ollama",),
    ladder=(DegradationLevel.FULL, DegradationLevel.FALLBACK_MODEL, DegradationLevel.CORE_NON_AI,
            DegradationLevel.CONTROLLED_FAILURE),
    validate=_validate_study, authorize=_authorize_rag, executor=_study,
    retrieval_method="corpus_hybrid",
))
