"""Research inside a matter, as operations.

    casespace.research.search     every corpus lookup a matter's research makes: a search, the other side,
                                  similar cases, a provision, a judge's mentions, a freshness check
    casespace.research.position   POST /casespace/{uid}/research/position[/stream]
    casespace.research.compare    POST /casespace/{uid}/research/authorities/{case_uid}/compare
    casespace.research.deep       POST /casespace/{uid}/research/deep (detached; can be stopped and resumed)

These go through the same door as every other expensive request. A matter's
search holds a heavy database slot exactly as a corpus search does, under the
same plan allowance, and is refused the same way when none is free. The
position, the comparison and deep research are model jobs, grounded in
retrieved passages.

What is different is who may ask. Each is authorized against the matter, at
admission and again when the job runs: the person must be able to edit that
matter's research, so access taken away while a job waited stops it there.

A search sends nothing to a model and carries no matter content into a prompt
(`matter_content="none"`). The others render the matter's details into a
prompt, which marks the job, and where that prompt may go is decided by
`llm/governance.route` (`matter_content="policy"`).
"""
from __future__ import annotations

from typing import Any

from Backend.orchestration import registry
from Backend.orchestration.contracts import (
    DegradationLevel,
    ExecutionMode,
    GroundingKind,
    OrchestrationError,
    PriorityClass,
    QueueClass,
    ResourceProfile,
    SLOClass,
)
from Backend.orchestration.registry import Operation
from Backend.orchestration.runtime import ExecutorResult, JobContext

_SEARCH_PROFILE = ResourceProfile(cpu=1.0, ram_gb=0.5, db_connections=2, heavy_db_slots=1, estimated_duration_s=25.0)
_AI_PROFILE = ResourceProfile(cpu=0.5, gpu=1, vram_gb=5.5, llm_tokens_est=3000, db_connections=2,
                              estimated_duration_s=90.0)
_DEEP_PROFILE = ResourceProfile(cpu=1.0, gpu=1, vram_gb=5.5, llm_tokens_est=3500, db_connections=3,
                                estimated_duration_s=240.0)
#: The corpus lookups one operation carries. Each is the same kind of work: read the corpus, keep the run.
SEARCH_KINDS: tuple[str, ...] = ("search", "contrary", "similar", "provision", "judicial", "monitor")


def _authorize_for(allowance: str):
    def _authorize(tenant, payload: dict[str, Any]) -> None:
        from Backend.authz import entitlements, guard
        from Backend.casespace.research import access
        from Backend.orchestration import control_plane

        principal = control_plane.principal_for(tenant)
        guard.require_active_principal(principal)
        entitlements.require_allowance(allowance, who=principal)
        # The matter, and the right to do research in it. A matter the person
        # cannot see is refused exactly as one that does not exist. A page
        # about a provision or a judge only reads, and needs only to read.
        if payload.get("kind") in ("provision", "judicial"):
            access.reader(str(payload.get("matter_uid") or ""), principal)
        else:
            access.writer(str(payload.get("matter_uid") or ""), principal)

    return _authorize


def _validate(payload: dict[str, Any], tenant) -> dict[str, Any]:
    if not str(payload.get("matter_uid") or "").strip():
        raise OrchestrationError("invalid_input", "A matter is required.")
    kind = payload.get("kind") or "search"
    if kind not in SEARCH_KINDS:
        raise OrchestrationError("invalid_input", f"Unknown kind of research '{kind}'.")
    needs_words = kind in ("search", "provision", "judicial")
    if needs_words and not str(payload.get("query") or "").strip() and not payload.get("question_uid"):
        raise OrchestrationError("invalid_input", "Ask a question or name a research question.")
    return payload


def _validate_matter(payload: dict[str, Any], tenant) -> dict[str, Any]:
    if not str(payload.get("matter_uid") or "").strip():
        raise OrchestrationError("invalid_input", "A matter is required.")
    return payload


def _classified(fn):
    """What the research modules refuse, said in the job's own terms: a thing
    that is not in this matter is `not_found`, a value that will not do is
    `invalid_input`. Left unclassified they would reach the lawyer as an
    unexplained failure."""
    import functools

    @functools.wraps(fn)
    def run(ctx: JobContext) -> ExecutorResult:
        from Backend.casespace.facts import ContextError
        from Backend.casespace.fields import FieldError

        try:
            return fn(ctx)
        except FieldError as exc:
            raise OrchestrationError("invalid_input", str(exc)) from None
        except ContextError as exc:
            code = {404: "not_found", 403: "permission_denied"}.get(exc.status, "conflict")
            raise OrchestrationError(code, exc.message, data={"reason": exc.code}) from None

    return run


@_classified
def _search(ctx: JobContext) -> ExecutorResult:
    from Backend.casespace.research import discover, lookups, monitor, search

    p = ctx.payload
    kind, uid = p.get("kind") or "search", p["matter_uid"]
    limit = int(p.get("limit") or 20)
    # `ctx.stage` names each strategy as it starts and is a cancellation point,
    # as it is for a corpus search.
    if kind == "contrary":
        result = discover.contrary(uid, query=p.get("query"), question_uid=p.get("question_uid"), limit=limit,
                                   on_phase=ctx.stage)
    elif kind == "similar":
        result = discover.similar(uid, question_uid=p.get("question_uid"), extra=p.get("query"), limit=limit)
    elif kind == "provision":
        result = lookups.provision(uid, p.get("query") or "", limit=limit)
    elif kind == "judicial":
        result = lookups.judicial_context(uid, p.get("query") or "", topic=p.get("topic"), limit=limit)
    elif kind == "monitor":
        result = monitor.check(uid, on_phase=ctx.stage)
    else:
        result = search.run(uid, p.get("query") or "", question_uid=p.get("question_uid"),
                            options=p.get("options"), limit=limit, on_phase=ctx.stage, job_uid=ctx.job_uid)
    return ExecutorResult(result=result, emit_done=False)


def _grounded(ctx: JobContext, result: dict[str, Any]) -> ExecutorResult:
    return ExecutorResult(
        result={**result, "job_id": ctx.job_uid},
        result_ref={"type": "research_run", "id": result.get("run_uid")},
        validation_status=result.get("verification_status"),
        provenance={"source_documents": sorted({str(e["case_uid"]) for e in result.get("evidence") or []
                                                if e.get("case_uid")}),
                    "prompt_version": result.get("prompt_version"), "retrieval_method": "corpus_hybrid"})


@_classified
def _position(ctx: JobContext) -> ExecutorResult:
    from Backend.casespace.research import position

    p = ctx.payload
    return _grounded(ctx, position.write(p["matter_uid"], p.get("query"), question_uid=p.get("question_uid"),
                                         options=p.get("options"), job=ctx))


@_classified
def _compare(ctx: JobContext) -> ExecutorResult:
    from Backend.casespace.research import compare

    p = ctx.payload
    return _grounded(ctx, compare.analyse(p["matter_uid"], str(p.get("case_uid") or ""),
                                          question_uid=p.get("question_uid"), focus=p.get("focus"), job=ctx))


@_classified
def _deep(ctx: JobContext) -> ExecutorResult:
    from Backend.casespace.research import deep

    p = ctx.payload
    report = deep.execute(p["matter_uid"], str(p.get("run_uid") or ""), job=ctx)
    return ExecutorResult(result={"run_uid": report["run_uid"], "status": report["status"],
                                  "incomplete": report["incomplete"], "job_id": ctx.job_uid},
                          result_ref={"type": "research_run", "id": report["run_uid"]})


def _dedupe_deep(payload: dict[str, Any], tenant) -> str | None:
    # One job per run at a time: a second click, or a resume while it is still
    # running, attaches to the job that is already doing it.
    return f"deep:{payload.get('run_uid')}"


registry.register(Operation(
    name="casespace.research.search", feature="search", queue_class=QueueClass.HEAVY, mode=ExecutionMode.ATTACHED,
    slo_class=SLOClass.ATTACHED_HEAVY, priority_class=PriorityClass.NORMAL,
    resource_profile=_SEARCH_PROFILE, timeout_s=300.0, max_attempts=1, hard_requires=("postgres",),
    ladder=(DegradationLevel.FULL, DegradationLevel.CONTROLLED_FAILURE),
    validate=_validate, authorize=_authorize_for("corpus_search"), executor=_search,
))

for _name, _executor in (("casespace.research.position", _position), ("casespace.research.compare", _compare)):
    registry.register(Operation(
        name=_name, feature="rag", queue_class=QueueClass.AI, mode=ExecutionMode.ATTACHED,
        slo_class=SLOClass.ATTACHED_AI, priority_class=PriorityClass.NORMAL,
        grounding=GroundingKind.EVIDENCE_GROUNDED, resource_profile=_AI_PROFILE, timeout_s=600.0, max_attempts=1,
        soft_requires=("ollama",),
        ladder=(DegradationLevel.FULL, DegradationLevel.FALLBACK_MODEL, DegradationLevel.CORE_NON_AI,
                DegradationLevel.CONTROLLED_FAILURE),
        validate=_validate_matter, authorize=_authorize_for("rag_corpus"), executor=_executor,
        retrieval_method="corpus_hybrid", matter_content="policy",
    ))

registry.register(Operation(
    name="casespace.research.deep", feature="rag", queue_class=QueueClass.AI, mode=ExecutionMode.DETACHED,
    slo_class=SLOClass.BACKGROUND, priority_class=PriorityClass.NORMAL, grounding=GroundingKind.EVIDENCE_GROUNDED,
    resource_profile=_DEEP_PROFILE, timeout_s=1800.0, max_attempts=1, soft_requires=("ollama",),
    ladder=(DegradationLevel.FULL, DegradationLevel.FALLBACK_MODEL, DegradationLevel.CORE_NON_AI,
            DegradationLevel.CONTROLLED_FAILURE),
    validate=_validate_matter, authorize=_authorize_for("rag_corpus"), executor=_deep,
    dedupe_key=_dedupe_deep, dedupe_scope="active",
    retrieval_method="corpus_hybrid", matter_content="policy",
))
