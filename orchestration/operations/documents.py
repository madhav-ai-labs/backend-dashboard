"""`documents.ingest` — the upload pipeline as a durable workflow.

    upload (synchronous: file stored, document row `pending`)
      └─ extract      HEAVY   text, classification, chunks
           ├─ timeline FAST   timeline candidates
           └─ issues   FAST   issue candidates
                └─ finalise FAST  document intelligence recorded, uploader notified

`POST /documents/upload` returns as soon as the file is stored, with the
workflow id; `GET /workflows/{id}/events` shows extraction progress. A step that
fails is retried on its own; completed steps never re-run. Every step snapshots
the document's storage hash and CANCELs if the document is deleted or replaced
while it waits.
"""
from __future__ import annotations

from typing import Any

from Backend.orchestration import registry
from Backend.orchestration.contracts import (
    DegradationLevel,
    ExecutionMode,
    OrchestrationError,
    PriorityClass,
    QueueClass,
    ResourceProfile,
    SLOClass,
    StalePolicy,
)
from Backend.orchestration.registry import Operation, WorkflowStep
from Backend.orchestration.runtime import ExecutorResult, JobContext


def _uid(ctx: JobContext) -> str:
    return ctx.payload["document_uid"]


def _authorize(tenant, payload: dict[str, Any]) -> None:
    """Each step processes a document its user can still read. Deleted, moved
    out of reach or access revoked: the step is refused (and not retried)."""
    from Backend.authz import guard, resources as res
    from Backend.orchestration import control_plane

    document = res.document(payload.get("document_uid") or "")
    if document is None:
        # Deleted while it waited: the same stale CANCEL as before.
        raise OrchestrationError("stale_input", f"Document {payload.get('document_uid')} no longer exists")
    guard.require("document.view", document, who=control_plane.principal_for(tenant))


def _missing(exc: LookupError) -> OrchestrationError:
    return OrchestrationError("stale_input", str(exc))


def _extract(ctx: JobContext) -> ExecutorResult:
    from Backend.documents import service

    ctx.stage("extracting")
    try:
        summary = service.extract_document(_uid(ctx), before_commit=ctx.before_commit)
    except LookupError as exc:
        raise _missing(exc) from None
    # Indexed by meaning in the same job, on this machine. Not a step of its
    # own: a second HEAVY job per upload would halve how many documents a
    # lawyer can upload at once under the same quota. It never fails the
    # extraction — a document that could not be embedded is still searchable
    # by its words, and its record says which.
    ctx.stage("indexing")
    try:
        summary["embedded"] = service.embed_document(_uid(ctx)).get("embedded", 0)
    except LookupError as exc:
        raise _missing(exc) from None
    except Exception as exc:  # noqa: BLE001
        from Backend.documents.service import log

        log.warning("document %s was extracted but not embedded: %s", _uid(ctx), type(exc).__name__)
        summary["embedded"] = 0
    return ExecutorResult(result=summary, emit_done=False)


def _timeline(ctx: JobContext) -> ExecutorResult:
    from Backend.documents import service

    ctx.stage("timeline")
    return ExecutorResult(result=service.timeline_candidates(_uid(ctx)), emit_done=False)


def _issues(ctx: JobContext) -> ExecutorResult:
    from Backend.documents import service

    ctx.stage("issues")
    return ExecutorResult(result=service.issue_candidates(_uid(ctx)), emit_done=False)


def _finalise(ctx: JobContext) -> ExecutorResult:
    from Backend.documents import service

    ctx.stage("finalising")
    try:
        document = service.finalise_document(_uid(ctx), ctx.payload.get("inputs") or {}, before_commit=ctx.before_commit)
    except LookupError as exc:
        raise _missing(exc) from None
    return ExecutorResult(result=document, result_ref={"type": "workspace_document", "id": _uid(ctx)})


_STEP = dict(feature="documents", mode=ExecutionMode.DETACHED, slo_class=SLOClass.BACKGROUND,
             priority_class=PriorityClass.NORMAL, internal=True, stale_policy=StalePolicy.CANCEL,
             version_inputs=("document",), max_attempts=3, timeout_s=300.0, authorize=_authorize,
             ladder=(DegradationLevel.FULL, DegradationLevel.CONTROLLED_FAILURE))

registry.register(Operation(name="documents.extract", queue_class=QueueClass.HEAVY, executor=_extract,
                            resource_profile=ResourceProfile(cpu=1.0, ram_gb=0.5, estimated_duration_s=15.0), **_STEP))
registry.register(Operation(name="documents.timeline", queue_class=QueueClass.FAST, executor=_timeline, **_STEP))
registry.register(Operation(name="documents.issues", queue_class=QueueClass.FAST, executor=_issues, **_STEP))
registry.register(Operation(name="documents.finalise", queue_class=QueueClass.FAST, executor=_finalise, **_STEP))


def _ingest(payload: dict[str, Any], tenant) -> list[WorkflowStep]:
    uid = payload.get("document_uid")
    if not uid:
        raise OrchestrationError("invalid_input", "document_uid is required.")
    step = {"document_uid": uid}
    steps = [
        WorkflowStep("extract", "documents.extract", step),
        WorkflowStep("timeline", "documents.timeline", step, depends_on=("extract",)),
        WorkflowStep("issues", "documents.issues", step, depends_on=("extract",)),
        WorkflowStep("finalise", "documents.finalise", step, depends_on=("extract", "timeline", "issues")),
    ]
    from Backend.casespace import facts
    from Backend.documents import service

    where = service.matter_of(uid)
    if where is not None and facts.available():
        # A document in a matter is also read into that matter: the patterns at
        # once, the model later (`operations/casespace.py`).
        steps.append(WorkflowStep("scan", "casespace.scan_document",
                                  {"document_uid": uid, "matter_uid": where["matter_uid"],
                                   **({"again": payload["again"]} if payload.get("again") else {})},
                                  depends_on=("finalise",)))
    return steps


registry.register(Operation(
    name="documents.ingest", feature="documents", queue_class=QueueClass.HEAVY, mode=ExecutionMode.DETACHED,
    slo_class=SLOClass.BACKGROUND, priority_class=PriorityClass.NORMAL, workflow=_ingest, authorize=_authorize,
    timeout_s=900.0, max_attempts=1,
))
