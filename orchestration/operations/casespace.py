"""`casespace.*` — work Madhav does inside one matter.

    casespace.read_document    the model reads one document into the matter's context

Every operation here carries a matter's content, says so (`matter_content`),
and opens a matter scope both when it is admitted and when it runs: the scope is
the authorization, and it is opened as the person the work is for. Access taken
away while a job waits stops it before the model is called.

`casespace.read_document` is `local_only`: a document is read on this
deployment whatever a firm has approved for anything else. It is background
work at the bottom of the model gate, yields to a lawyer's own request between
tokens, and resumes at the window it had reached (`casespace/reading.py`).
"""
from __future__ import annotations

from typing import Any

from Backend.config import get_settings
from Backend.llm.scheduler import P3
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
)
from Backend.orchestration.registry import Operation
from Backend.orchestration.runtime import ExecutorResult, JobContext, JobDeferred

#: How long to wait before trying again when the local model is down. The
#: attempt is refunded: an outage must not march a case file to the dead letter.
MODEL_DOWN_PAUSE_S = 120.0


def _validate(payload: dict[str, Any], tenant) -> dict[str, Any]:
    missing = [k for k in ("matter_uid", "document_uid") if not payload.get(k)]
    if missing:
        raise OrchestrationError("invalid_input", f"Reading a document needs {', '.join(missing)}.")
    return payload


def _authorize(tenant, payload: dict[str, Any]) -> None:
    from Backend.casespace import scope as cs_scope

    scope = cs_scope.for_job(tenant, payload, "extract")
    if not scope.documents(uids=[str(payload.get("document_uid") or "")]):
        # Not in this matter, deleted, or not readable by this person: one answer.
        raise OrchestrationError("not_found", "That document could not be found.")


def _authorize_scan(tenant, payload: dict[str, Any]) -> None:
    from Backend.casespace import scope as cs_scope

    scope = cs_scope.for_job(tenant, payload, "scan")
    if not scope.documents(uids=[str(payload.get("document_uid") or "")]):
        raise OrchestrationError("stale_input", f"Document {payload.get('document_uid')} is no longer readable")


def _dedupe(payload: dict[str, Any], tenant) -> str | None:
    # One reading of one version of a document's text. A re-read after the
    # bytes changed carries a different `content_hash`; one asked for by hand
    # carries `again`.
    #
    # ⚠️ **`from_window` is part of the key because a resumed reading is a
    # different job, not a replay.** Without it the continuation a long
    # document queues for itself is deduped against the run that queued it and
    # silently dropped, which is the same stall this was meant to end.
    return (f"read:{payload.get('document_uid')}:{payload.get('content_hash') or ''}:"
            f"{payload.get('again') or ''}:{int(payload.get('from_window') or 0)}")


def _read(ctx: JobContext) -> ExecutorResult:
    from Backend.casespace import extraction, reading, scope as cs_scope
    from Backend.documents import service as documents
    from Backend.llm.adapter import ModelYielded, generate_background_completion

    uid = ctx.payload["document_uid"]
    scope = cs_scope.for_job(ctx.tenant, ctx.payload, "extract")
    done = documents.reading_progress(uid)
    # What an earlier run of *this* prompt version already read. A different
    # version is not resumed, it is re-read from the beginning.
    prior = done if done.get("version") == extraction.PROMPT_VERSION else {}
    start = int(prior.get("windows_done") or 0)
    model = get_settings().ollama_model

    def generate(prompt: str) -> str:
        return generate_background_completion(prompt, style=extraction.STYLE, priority=lambda: ctx.gate_priority,
                                              max_tokens=700)

    def between() -> None:
        ctx.checkpoint()
        ctx.reauthorize()

    def progress(state: dict[str, Any]) -> None:
        documents.record_reading(uid, {**state, "state": "reading", "version": extraction.PROMPT_VERSION})
        ctx.emit("stage", {"stage": "reading", **state})

    ctx.stage("reading", document_uid=uid, from_window=start)
    documents.record_reading(uid, {"state": "reading", "version": extraction.PROMPT_VERSION})
    try:
        result = reading.read(scope, uid, generate=generate, start=start, model_name=model,
                              job_id=ctx.job.get("id"), between=between, progress=progress)
    except reading.DocumentGone as exc:
        raise OrchestrationError("stale_input", str(exc)) from None
    except ModelYielded as exc:
        raise JobDeferred(str(exc), delay_s=1.0, yielded=True) from None
    except OrchestrationError as exc:
        if exc.code == "dependency_unavailable":
            documents.record_reading(uid, {"state": "waiting", "reason": "The model on this deployment is not "
                                                                         "available. Reading will resume when it is."})
            raise JobDeferred(exc.detail, delay_s=MODEL_DOWN_PAUSE_S) from None
        raise
    # A run stops either at the end of the document or on its window budget.
    # Budget-stopped and having made progress, it queues the next run itself;
    # `result["windows"] > start` is what stops a run that read nothing from
    # re-queueing for ever.
    continuing = not result["complete"] and result["windows"] > start
    # The counts are the document's, not this run's. `record_reading` merges
    # into one object per document, so each run must add to what is there or a
    # resumed reading would report only its last stretch.
    #
    # ⚠️ `dropped` is deliberately NOT one of these. It is a count in the
    # document's metadata but a dict of reasons in `result`, and `reading_finished`
    # sums `result["dropped"].values()` -- so folding the running total into the
    # dict handed to it replaces that dict with an int and the job dies in
    # `reading_finished`. It is accumulated separately, just below.
    running = {k: int(prior.get(k) or 0) + int(result[k] or 0)
               for k in ("recorded", "proposed", "events", "people")}
    dropped_total = int(prior.get("dropped") or 0) + sum(result["dropped"].values())
    documents.record_reading(uid, {
        "state": "reading" if continuing else ("read" if result["complete"] else "partly_read"),
        "version": extraction.PROMPT_VERSION,
        "windows_done": result["windows"],
        # A run that read nothing new has no page of its own to report, and
        # must not erase the page an earlier run reached.
        "pages_read": result["pages_read"] if result["pages_read"] is not None else prior.get("pages_read"),
        "complete": result["complete"], **running, "dropped": dropped_total,
    }, finished=not continuing)
    if continuing:
        from Backend.orchestration import request_manager as rm
        try:
            rm.submit("casespace.read_document", {**ctx.payload, "from_window": result["windows"]}, ctx.tenant)
        except OrchestrationError as exc:
            # The allowance or the queue says not now. The reading stops here
            # and says so rather than claiming it is still going.
            documents.record_reading(uid, {"state": "partly_read", "reason": exc.detail}, finished=True)
            documents.reading_finished(uid, {**result, **running})
    else:
        # Said once per reading, with the whole document's counts.
        documents.reading_finished(uid, {**result, **running})
    return ExecutorResult(
        status=JobStatus.SUCCEEDED,
        result={k: result[k] for k in ("recorded", "proposed", "skipped", "conflicting", "affects", "dropped",
                                       "events", "people", "contradictions", "gaps", "windows", "pages_read",
                                       "complete", "batch_uid", "version")},
        result_ref={"type": "workspace_document", "id": uid},
        validation_status="evidence_checked",
        provenance={"source_documents": [uid], "prompt_version": extraction.PROMPT_VERSION},
    )


def _scan(ctx: JobContext) -> ExecutorResult:
    """The last step of an upload into a matter: read the document with fixed
    patterns now, and queue the model's reading of it for later."""
    from Backend.casespace import reading
    from Backend.documents import service as documents
    from Backend.orchestration import request_manager as rm

    uid, matter_uid = ctx.payload["document_uid"], ctx.payload["matter_uid"]
    where = documents.matter_of(uid)
    if where is None or where["matter_uid"] != matter_uid:
        raise OrchestrationError("stale_input", f"Document {uid} is no longer in that matter")
    if where["extraction_status"] != "completed":
        # Nothing to read: no text layer, a kind of file that is not read, or
        # a failed extraction. The document's own state already says which.
        documents.record_reading(uid, {"state": "not_applicable"})
        return ExecutorResult(result={"scanned": False}, emit_done=False)

    ctx.stage("scanning")
    try:
        found = reading.scan(matter_uid, uid, tenant=ctx.tenant)
    except reading.DocumentGone as exc:
        raise OrchestrationError("stale_input", str(exc)) from None
    documents.record_reading(uid, {k: found[k] for k in ("recorded", "proposed", "skipped")}, key="scan",
                             finished=True)

    queued, reason = False, None
    if not get_settings().enable_llm:
        reason = "Reading documents with the model is switched off on this deployment."
    else:
        try:
            rm.submit("casespace.read_document",
                      {"matter_uid": matter_uid, "document_uid": uid, "content_hash": where["storage_hash"],
                       # Asked for again by hand: a new reading, not a replay of the last.
                       **({"again": ctx.payload["again"]} if ctx.payload.get("again") else {})},
                      ctx.tenant)
            queued = True
        except OrchestrationError as exc:
            # A daily allowance reached, or no room in the queue. The document
            # is processed and searchable; only the reading waits, and says why.
            reason = exc.detail
    documents.record_reading(uid, {"state": "queued"} if queued else {"state": "not_queued", "reason": reason})
    return ExecutorResult(result={"scanned": True, **found, "reading_queued": queued, "reason": reason},
                          emit_done=False)


registry.register(Operation(
    name="casespace.scan_document",
    feature="documents",
    queue_class=QueueClass.FAST,
    mode=ExecutionMode.DETACHED,
    slo_class=SLOClass.BACKGROUND,
    priority_class=PriorityClass.NORMAL,
    internal=True,
    matter_content="local_only",
    max_attempts=3,
    timeout_s=300.0,
    authorize=_authorize_scan,
    executor=_scan,
    ladder=(DegradationLevel.FULL, DegradationLevel.CONTROLLED_FAILURE),
))


registry.register(Operation(
    name="casespace.read_document",
    feature="documents",
    queue_class=QueueClass.AI,
    mode=ExecutionMode.DETACHED,
    slo_class=SLOClass.BACKGROUND,
    priority_class=PriorityClass.BACKGROUND,
    gate_priority_override=P3,
    grounding=GroundingKind.EVIDENCE_GROUNDED,
    matter_content="local_only",
    resource_profile=ResourceProfile(cpu=0.3, gpu=1, vram_gb=5.5, llm_tokens_est=2500, estimated_duration_s=120.0),
    # A long document is many model calls. The job yields and resumes; this is
    # the ceiling for one uninterrupted run, not for the whole reading.
    timeout_s=float(get_settings().llm_timeout_seconds) * 12 + 300.0,
    max_attempts=3,
    queue_ttl_s=30 * 86_400.0,
    soft_requires=("ollama",),
    ladder=(DegradationLevel.FULL, DegradationLevel.CONTROLLED_FAILURE),
    validate=_validate,
    authorize=_authorize,
    executor=_read,
    dedupe_key=_dedupe,
    retrieval_method="document_passages_in_order",
))
