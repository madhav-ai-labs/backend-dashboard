"""Study Mode as orchestration operations.

    study.answer             POST /study/answer/stream — one question explained,
                             streamed; a committed answer is kept as a turn of
                             a `study` session
    study.answer_material    the same, for a question that carries the person's
                             own material (pasted text or a file they uploaded):
                             carried out on this deployment only

Study Mode is its own surface: these were registered beside the Research
operations and now stand apart from them. What they share with Research is the
grounding contract (`_grounded_result`) and the plan allowance a corpus answer
spends (`_authorize_rag`), which are imported, not copied, so a change to
either reaches both.

Two operations rather than one with a flag, because where a job's prompts may
go is declared per operation (`Operation.matter_content`) and decided before
any model is offered. A question about public judgments may use whatever the
deployment's ordinary policy allows. A question that carries something a person
pasted or uploaded is never sent to an external model: it is declared
`local_only`, so `llm/governance.route` gives it the local model or nothing.
"""
from __future__ import annotations

from typing import Any

from Backend.orchestration import registry
from Backend.orchestration.contracts import (
    DegradationLevel,
    ExecutionMode,
    GroundingKind,
    JobStatus,
    OrchestrationError,
    PriorityClass,
    QueueClass,
    SLOClass,
)
from Backend.orchestration.operations.research import _AI_PROFILE, _authorize_rag, _grounded_result
from Backend.orchestration.registry import Operation
from Backend.orchestration.runtime import ExecutorResult, JobContext

#: The request fields that shape an answer. Everything but the question is optional.
_OPTIONS = ("format", "depth", "plain_language", "source_first", "year_from", "year_to", "case_uid",
            "material_text", "material_uid", "session_uid", "follow_up")


def _study(ctx: JobContext) -> ExecutorResult:
    """One study question. The pipeline reports its own stages and streams its
    own tokens through this job (`study/service.py`); what is decided here is
    what the job's outcome is, and whether anything is kept."""
    from Backend.study import service as study
    from Backend.study.conversation import NotAStudySession
    from Backend.study.material import MaterialError

    p = ctx.payload
    options = {k: p[k] for k in _OPTIONS if p.get(k) is not None}
    try:
        internal = study.answer_question(p["question"], p.get("template"), priority=ctx.gate_priority, **options)
    except NotAStudySession:
        # Not there, not a study conversation, or not this person's: one answer for all three.
        raise OrchestrationError("not_found", "That study conversation could not be found.") from None
    except MaterialError as exc:
        raise OrchestrationError(exc.code, str(exc)) from None
    executed = _grounded_result(ctx, internal, case_uid=(internal.get("diagnostics") or {}).get("case_uid"))
    presented = study.present(p["question"], internal, job_id=ctx.job_uid,
                              **({"degradation": ctx.degradation} if ctx.degradation else {}))
    if internal["status"] == "ok" and executed.status is not JobStatus.VALIDATION_FAILED:
        # The commit point. A Stop pressed before this wins, and then no session
        # exists; after it the answer is kept and the cancel is refused.
        ctx.before_commit()
        presented["session_uid"] = study.record(p["question"], presented, job_id=ctx.job_uid,
                                                session_uid=p.get("session_uid"), subject=internal.get("subject"))
        executed.result_ref = {"type": "study_answer", "id": presented["session_uid"]}
    else:
        executed.result_ref = {"type": "study_answer", "id": ctx.job_uid}
    executed.result = presented
    diagnostics = internal.get("diagnostics") or {}
    # What kind of answer this was, for provenance. Never the question.
    executed.provenance = {**(executed.provenance or {}),
                           "prompt_version": diagnostics.get("template_version"),
                           **{k: diagnostics[k] for k in ("intent", "presentation", "intent_version")
                              if diagnostics.get(k) is not None}}
    return executed


def _validate_study(payload: dict[str, Any], tenant) -> dict[str, Any]:
    from Backend.study.templates import TEMPLATE_IDS

    if not (payload.get("question") or "").strip():
        raise OrchestrationError("invalid_input", "A question is required.")
    template = payload.get("template")
    if template and template not in TEMPLATE_IDS:
        raise OrchestrationError("invalid_input", f"Unknown template '{template}'. Expected one of: {', '.join(TEMPLATE_IDS)}")
    return payload


def _validate_material(payload: dict[str, Any], tenant) -> dict[str, Any]:
    payload = _validate_study(payload, tenant)
    if not (payload.get("material_text") or "").strip() and not payload.get("material_uid"):
        raise OrchestrationError("invalid_input", "This operation answers from material the person supplied; none was given.")
    return payload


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
# The same pipeline with something of the person's own in the prompt. No
# FALLBACK_MODEL rung: there is no other model this content may be sent to.
registry.register(Operation(
    name="study.answer_material", feature="study", queue_class=QueueClass.AI, mode=ExecutionMode.ATTACHED,
    slo_class=SLOClass.ATTACHED_AI, priority_class=PriorityClass.NORMAL, grounding=GroundingKind.EVIDENCE_GROUNDED,
    resource_profile=_AI_PROFILE, timeout_s=600.0, max_attempts=1, soft_requires=("ollama",),
    ladder=(DegradationLevel.FULL, DegradationLevel.CORE_NON_AI, DegradationLevel.CONTROLLED_FAILURE),
    validate=_validate_material, authorize=_authorize_rag, executor=_study,
    retrieval_method="corpus_hybrid", matter_content="local_only",
))
