"""The Drafting Studio's model work as orchestration operations.

    drafting.generate    POST /drafting/generate[/stream]   generative, attached
    drafting.refine      POST /drafting/refine[/stream]     stale CANCEL + per-artifact lock + CAS
    drafting.review      POST /drafting/review/stream       background priority (P1), SNAPSHOT
    drafting.export_pdf  POST /drafting/export-pdf          HEAVY, attached

The executors run the drafting router's own `_prepare_*` / `_finalise_*` /
`_commit_*` functions — one copy of every post-generation check — and emit the
same SSE frames the studio already reads. What changed is around them:

* the stream is a VIEW of a durable job. Navigating away no longer throws a
  draft away: the job finishes and commits, and the studio can reattach.
* **Stop** is `POST /jobs/{id}/cancel`: generation halts between tokens and
  nothing is written — the commit is a compare-and-set that a cancel always wins.
* a refinement is checked against the draft's text at its commit point; if the
  lawyer edited the draft while it ran, it is CANCELLED rather than applied over
  their newer words (§25), and the artifact write itself is a CAS on that text.

Drafting has no cached-result rung and its non-AI rung produces no text: a
pleading the model did not write is not a fallback, it is a fabrication. So the
ladder here is primary model → another local model → controlled failure.
"""
from __future__ import annotations

import logging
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
    ResourceProfile,
    SLOClass,
    StalePolicy,
    classify_exception,
)
from Backend.orchestration.registry import Operation
from Backend.orchestration.runtime import ExecutorResult, JobCancelled, JobContext, JobDeferred, StaleRequeue

log = logging.getLogger("madhav.orchestration.drafting")

_LADDER = (DegradationLevel.FULL, DegradationLevel.FALLBACK_MODEL, DegradationLevel.CONTROLLED_FAILURE)
_DRAFT_PROFILE = ResourceProfile(cpu=0.5, gpu=1, vram_gb=5.5, llm_tokens_est=4000, db_connections=2,
                                 estimated_duration_s=180.0)
_CONTROL = ("cancelled", "timeout", "stale_input", "conflict")


def _feature_error(exc: BaseException, legacy_code: str) -> BaseException:
    """Classify a failure, keeping the SSE `code` the studio already understands."""
    if isinstance(exc, (JobCancelled, JobDeferred, StaleRequeue)):
        return exc
    if isinstance(exc, OrchestrationError) and (exc.code in _CONTROL or "code" in exc.data):
        return exc
    if isinstance(exc, OrchestrationError) and exc.data.get("matter_content"):
        # A draft for a matter that could only be written on this deployment,
        # and could not be just now (`llm/adapter._matter_refusal`). It keeps
        # its own class and its own words: a 503 to try again, saying that
        # nothing was sent elsewhere. Relabelled as a generic generation
        # failure it would reach a blocking caller as an unexplained 500.
        return exc
    from fastapi import HTTPException

    err = classify_exception(exc)
    code = legacy_code
    if isinstance(exc, HTTPException) and isinstance(exc.detail, dict):
        code = exc.detail.get("code") or legacy_code
        err = OrchestrationError(err.code, exc.detail.get("message") or err.detail)
    return OrchestrationError(err.code, err.detail, retry_after_s=err.retry_after_s, data={**err.data, "code": code})


def _mark_matter_draft(artifact: dict[str, Any], task: str) -> None:
    """A draft inside a matter is that matter's content.

    Refining or reviewing one puts its text in a prompt. Marking the job here,
    before any model is called, is what makes `llm/governance.route` weigh the
    matter's own processing setting and the firm's policy, exactly as it does
    for generation. Without it the draft would be routed by its own
    classification alone, and a matter kept on this deployment could reach an
    external model. A draft outside a matter is not marked and routes as it did.
    """
    if not artifact.get("matter_id"):
        return
    from Backend.llm import governance

    governance.mark_matter_content(int(artifact["matter_id"]), task, classification=artifact.get("classification"))


def _model_error(code: str, message: str) -> OrchestrationError:
    return OrchestrationError("dependency_unavailable", message, data={"code": code})


# ---------------------------------------------------------------------------
# Generate
# ---------------------------------------------------------------------------

def _validate_generate(payload: dict[str, Any], tenant) -> dict[str, Any]:
    from fastapi import HTTPException

    from Backend.config import get_settings
    from Backend.drafting import drafting_router as dr

    request = dr.DraftRequest(**payload)
    dr._resolve_or_400(request.draft_type)
    if not get_settings().enable_llm:
        raise HTTPException(status_code=503, detail={"code": "llm_disabled", "message": "Draft generation is disabled."})
    return payload


def _as(tenant):
    from Backend.orchestration import control_plane

    return control_plane.principal_for(tenant)


def _authorize_generate(tenant, payload: dict[str, Any]) -> None:
    """A new draft lands in a matter (or the context): creating it there, and
    reading the research session it cites, must both be allowed."""
    from Backend.authz import guard, resources as res

    who = _as(tenant)
    matter_uid = payload.get("matter_uid")
    if matter_uid:
        matter = res.matter(matter_uid)
        guard.require("artifact.create", res.in_matter(matter, "artifact", feature="drafting") if matter else None,
                      who=who)
    else:
        guard.require("artifact.create", res.in_context(tenant.organization_id, "artifact", feature="drafting",
                                                        creator=tenant.user_id), who=who)
    if payload.get("session_uid"):
        guard.require("session.view", res.session(payload["session_uid"]), who=who)


def _authorize_artifact(*verbs: str):
    def check(tenant, payload: dict[str, Any]) -> None:
        from Backend.authz import guard, resources as res

        guard.require_any(tuple(f"artifact.{v}" for v in verbs), res.artifact(payload.get("artifact_uid") or ""),
                          who=_as(tenant))
    return check


def _authorize_export(tenant, payload: dict[str, Any]) -> None:
    from Backend.authz.principal import acting_as
    from Backend.drafting import drafting_router as dr

    with acting_as(_as(tenant)):
        dr.authorize_export(payload)


def _blocking(ctx: JobContext) -> bool:
    """The blocking endpoints make one blocking model call, as they always did;
    the streaming ones stream. Either way it is the same job."""
    return ctx.payload.get("transport") == "blocking"


def _generate(ctx: JobContext) -> ExecutorResult:
    # The model is called through the drafting router's own names, so a check
    # suite's scripted model (a module attribute there) is what runs.
    from Backend.drafting import drafting_router as dr

    try:
        ctx.stage("preparing")
        prep = dr._prepare_generate(dr.DraftRequest(**ctx.payload))
        if _blocking(ctx):
            try:
                generated = dr.generate_llm_completion(prep.prompt, style="drafting")
                if not generated or not generated.strip():
                    raise RuntimeError("Ollama returned an empty draft")
            except (JobCancelled, OrchestrationError):
                raise
            except Exception as exc:
                log.warning("draft generation failed: %s: %s", type(exc).__name__, exc)
                raise OrchestrationError(
                    "dependency_unavailable",
                    "The model could not generate this draft. The existing document was not changed.",
                    data={"code": "draft_generation_failed"},
                ) from None
            ctx.stage("saving")
            result = dr._finalise_generate(prep, generated)
            return _generated(ctx, prep, result)
        buffer = ""
        streaming = False
        for token in dr.stream_llm_completion(prep.prompt, style="drafting"):
            if dr._INTERRUPTED_MARKER in token:
                raise _model_error("generation_interrupted",
                                   f"The model stopped part-way through. Nothing was saved. {token.strip()}")
            if not streaming:
                streaming = True
                ctx.stage("generating")
            buffer += token
            ctx.token(token)
        ctx.stage("validating")
        if not buffer.strip():
            raise _model_error("empty_draft", "The model returned nothing. No draft was created.")
        ctx.stage("saving")
        result = dr._finalise_generate(prep, buffer)
    except BaseException as exc:  # noqa: BLE001 — classified, never swallowed
        raise _feature_error(exc, "draft_generation_failed") from None
    return _generated(ctx, prep, result)


def _generated(ctx: JobContext, prep, result: dict[str, Any]) -> ExecutorResult:
    artifact = result.get("artifact") or {}
    return ExecutorResult(
        status=JobStatus.SUCCEEDED,
        result={**result, "job_id": ctx.job_uid},
        result_ref={"type": "artifact", "id": artifact.get("artifact_uid")},
        provenance={"source_documents": sorted({str(e.get("case_uid")) for e in prep.evidence if e.get("case_uid")}),
                    "source_paragraphs": [str(e["paragraph_uid"]) for e in prep.evidence if e.get("paragraph_uid")],
                    "prompt_version": prep.template_key, "retrieval_method": "drafting_evidence" if prep.evidence else None},
    )


registry.register(Operation(
    name="drafting.generate", feature="drafting", queue_class=QueueClass.AI, mode=ExecutionMode.ATTACHED,
    slo_class=SLOClass.ATTACHED_AI, priority_class=PriorityClass.NORMAL, grounding=GroundingKind.GENERATIVE,
    resource_profile=_DRAFT_PROFILE, timeout_s=900.0, max_attempts=1, soft_requires=("ollama",),
    ladder=_LADDER, validate=_validate_generate, authorize=_authorize_generate, executor=_generate,
))


# ---------------------------------------------------------------------------
# Refine
# ---------------------------------------------------------------------------

def _validate_refine(payload: dict[str, Any], tenant) -> dict[str, Any]:
    from Backend.drafting import drafting_router as dr

    dr._prepare_refine(dr.RefineRequest(**payload))  # 404 / 400 before a job exists
    return payload


def _refine(ctx: JobContext) -> ExecutorResult:
    from Backend.config import get_settings
    from Backend.drafting import drafting_router as dr
    from Backend.orchestration import locks

    request = dr.RefineRequest(**ctx.payload)
    try:
        ctx.stage("connecting")
        prep = dr._prepare_refine(request)
        _mark_matter_draft(prep.artifact, "draft_refine")
        matter = None
        ctx.stage("reading", scope=prep.scope.as_dict())
        if prep.deterministic:
            # Nothing to stream: the edit is a substitution, already computed.
            ctx.stage("applying")
            with locks.hold(locks.artifact_key(request.artifact_uid)):
                result = dr._commit_refine(prep, request.instruction, prep.deterministic.content,
                                           rule=prep.deterministic.rule)
        else:
            if not get_settings().enable_llm:
                raise OrchestrationError("dependency_unavailable", "Draft refinement is disabled on this deployment.",
                                         data={"code": "llm_disabled"})
            ctx.stage("locating")
            matter = _refine_context(prep.artifact, request.instruction)
            prompt = dr.build_refine_prompt(prep.previous, request.instruction, prep.template_title, prep.scope,
                                            matter_block=matter.block if matter is not None else "")
            if _blocking(ctx):
                try:
                    refined = dr.generate_llm_completion(prompt, style="drafting")
                except (JobCancelled, OrchestrationError):
                    raise
                except Exception as exc:
                    raise OrchestrationError("dependency_unavailable", f"Refinement generation failed: {exc}",
                                             data={"code": "refine_failed", "http_status": 502}) from None
                with locks.hold(locks.artifact_key(request.artifact_uid)):
                    result = dr._commit_refine(prep, request.instruction, refined or "")
                return _refined(ctx, prep, result, matter)
            buffer = ""
            streaming = False
            for token in dr.stream_llm_completion(prompt, style="drafting"):
                if not streaming:
                    streaming = True
                    ctx.stage("applying")
                buffer += token
                ctx.token(token)
            ctx.stage("validating")
            if not buffer.strip():
                raise _model_error("empty_refinement", "The model returned nothing. The draft is unchanged.")
            ctx.stage("committing")
            with locks.hold(locks.artifact_key(request.artifact_uid)):
                result = dr._commit_refine(prep, request.instruction, buffer)
    except BaseException as exc:  # noqa: BLE001
        raise _feature_error(exc, "refine_failed") from None
    return _refined(ctx, prep, result, matter)


def _refine_context(artifact: dict[str, Any], instruction: str):
    """The matter's context pack for an edit of one of its drafts, or None for a
    draft outside a matter (`casespace/draft_context.for_refine`)."""
    if not artifact.get("matter_id"):
        return None
    from Backend.casespace import draft_context

    return draft_context.for_refine(artifact, instruction)


def _refined(ctx: JobContext, prep, result: dict[str, Any], matter=None) -> ExecutorResult:
    # `matter_context` says what an edit sent to a model was given about the
    # draft's matter. Absent outside a matter, and for an edit no model made.
    extra = {"matter_context": matter.summary()} if matter is not None else {}
    return ExecutorResult(
        status=JobStatus.SUCCEEDED,
        result={**result, **extra, "job_id": ctx.job_uid},
        result_ref={"type": "artifact_version", "id": result.get("version_id")} if result.get("version_id") else None,
        provenance={"prompt_version": prep.template_key},
    )


registry.register(Operation(
    name="drafting.refine", feature="drafting", queue_class=QueueClass.AI, mode=ExecutionMode.ATTACHED,
    slo_class=SLOClass.ATTACHED_AI, priority_class=PriorityClass.NORMAL, grounding=GroundingKind.GENERATIVE,
    stale_policy=StalePolicy.CANCEL, version_inputs=("artifact",),
    resource_profile=_DRAFT_PROFILE, timeout_s=900.0, max_attempts=1, soft_requires=("ollama",),
    ladder=_LADDER, validate=_validate_refine, authorize=_authorize_artifact("edit"), executor=_refine,
))


# ---------------------------------------------------------------------------
# Review
# ---------------------------------------------------------------------------

def _validate_review(payload: dict[str, Any], tenant) -> dict[str, Any]:
    from fastapi import HTTPException

    from Backend.artifacts.service import get_artifact
    from Backend.drafting import content as content_layer

    artifact = get_artifact(payload.get("artifact_uid") or "", ("review", "suggest"))
    if not artifact:
        raise HTTPException(status_code=404, detail=f"Artifact '{payload.get('artifact_uid')}' not found.")
    from Backend.drafting.drafting_router import in_named_matter

    in_named_matter(artifact, payload.get("draft_of_matter"))
    if not content_layer.to_plain_text(artifact.get("content") or "").strip():
        raise HTTPException(status_code=400, detail="Artifact has no content to review.")
    return payload


def _review(ctx: JobContext) -> ExecutorResult:
    from Backend.artifacts.service import get_artifact, update_artifact_content_json
    from Backend.config import get_settings
    from Backend.drafting import content as content_layer, review
    from Backend.drafting.analyzer import analyze_draft
    from Backend.drafting.template_matcher import is_acceptable, resolve_template
    from Backend.drafting.templates_registry import TEMPLATES
    from Backend.drafting import drafting_router as dr

    uid = ctx.payload["artifact_uid"]
    try:
        artifact = get_artifact(uid, ("review", "suggest"))
        if not artifact:
            raise OrchestrationError("not_found", f"Artifact '{uid}' not found.")
        if ctx.payload.get("draft_of_matter") and str(artifact.get("matter_uid") or "") != str(ctx.payload["draft_of_matter"]):
            raise OrchestrationError("not_found", "That draft is not in this matter.")
        _mark_matter_draft(artifact, "draft_review")
        draft = artifact.get("content") or ""
        content_json = artifact.get("content_json") or {}
        template_key = content_json.get("template_key") or artifact.get("artifact_type")
        version = content_layer.content_version(draft)
        match = resolve_template(template_key) if template_key else None
        resolved_key = match.template_key if (match and is_acceptable(match)) else None

        ctx.stage("reading", version=version)
        if not get_settings().enable_llm:
            raise OrchestrationError(
                "dependency_unavailable",
                "AI review is unavailable — no model is configured. The deterministic checks above are unaffected.",
                data={"code": "llm_disabled"},
            )
        rule_findings = analyze_draft(draft, resolved_key, verify_authorities=True)
        prompt = review.build_review_prompt(content_layer.to_plain_text(draft), TEMPLATES.get(resolved_key or "", {}),
                                            review.rule_fingerprints(rule_findings))
        ctx.stage("reviewing")
        result = review.ReviewResult()
        index = 0
        for kind, item in review.review_stream(draft, resolved_key, rule_findings,
                                               dr.stream_llm_completion(prompt, style="brief")):
            ctx.checkpoint()  # a Stop lands between findings, not only at the commit
            if kind == review.BRIEF:
                result.brief = item
                ctx.emit("brief", {"text": item})
            else:
                result.findings.append(item)
                ctx.emit("finding", item.as_insight(index))
                index += 1
        # Persisted only once the review has actually finished, stamped with the
        # version it read — a cancelled review records nothing.
        ctx.before_commit()
        update_artifact_content_json(uid, {"ai_review": result.as_dict(version)}, ("review", "suggest"))
    except BaseException as exc:  # noqa: BLE001
        raise _feature_error(exc, "review_failed") from None
    return ExecutorResult(
        status=JobStatus.SUCCEEDED,
        result={"status": "complete", "version": version, "brief": result.brief, "count": len(result.findings),
                "job_id": ctx.job_uid},
        result_ref={"type": "artifact_review", "id": f"{uid}:{version}"},
        provenance={"prompt_version": resolved_key},
    )


registry.register(Operation(
    name="drafting.review", feature="drafting", queue_class=QueueClass.AI, mode=ExecutionMode.ATTACHED,
    # P1: the lawyer started this, but is not waiting on it — their next
    # generate or refine (P0) goes first if both want the model.
    slo_class=SLOClass.ATTACHED_AI, priority_class=PriorityClass.BACKGROUND, grounding=GroundingKind.GENERATIVE,
    stale_policy=StalePolicy.SNAPSHOT, version_inputs=("artifact",),
    resource_profile=_DRAFT_PROFILE, timeout_s=900.0, max_attempts=1, soft_requires=("ollama",),
    ladder=_LADDER, validate=_validate_review, authorize=_authorize_artifact("review", "suggest"),
    executor=_review,
))


# ---------------------------------------------------------------------------
# Export
# ---------------------------------------------------------------------------

def _export(ctx: JobContext) -> ExecutorResult:
    from Backend.drafting import drafting_router as dr

    ctx.stage("rendering")
    try:
        result = dr.render_pdf(dr.ExportPdfRequest(**ctx.payload))
    except BaseException as exc:  # noqa: BLE001
        raise _feature_error(exc, "export_failed") from None
    return ExecutorResult(result=result, emit_done=False)


registry.register(Operation(
    name="drafting.export_pdf", feature="drafting", queue_class=QueueClass.HEAVY, mode=ExecutionMode.ATTACHED,
    slo_class=SLOClass.ATTACHED_HEAVY, priority_class=PriorityClass.NORMAL,
    resource_profile=ResourceProfile(cpu=1.0, ram_gb=0.5, estimated_duration_s=10.0), timeout_s=180.0, max_attempts=1,
    soft_requires=("weasyprint",), ladder=(DegradationLevel.FULL, DegradationLevel.CORE_NON_AI,
                                          DegradationLevel.CONTROLLED_FAILURE),
    authorize=_authorize_export, executor=_export,
))
