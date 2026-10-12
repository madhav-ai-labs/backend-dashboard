"""Job execution: the one path every job runs through, attached or detached.

`execute_job` is called by an attached request's job thread and by pool workers
alike, so there is exactly one implementation of:

    claim (CAS) → re-authorize (§32) → stale check (§25) → acquire resources (§11)
    → run the executor inside a JobContext → validate → commit (CAS) → finish
    → provenance (§27) + cost (§20) + audit (§33) + advance the workflow (§3)

and of failure handling: cancel, retry with backoff and jitter (§15), dead
letter, degradation already applied inside the executor (§23).

Executors never touch orchestration tables. They receive a `JobContext` and use
it to report progress, check for cancellation, call the model through the
routing ladder, and mark the moment they are about to write.
"""
from __future__ import annotations

import contextvars
import logging
import random
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Iterator

from Backend.db import db_cursor
from Backend.orchestration import audit, events, registry, store
from Backend.orchestration.contracts import (
    AuditEventType,
    DegradationLevel,
    ExecutionMode,
    GroundingKind,
    JobStatus,
    OrchestrationError,
    ResourceProfile,
    StalePolicy,
    TenantContext,
    classify_exception,
)

log = logging.getLogger("madhav.orchestration.runtime")

LEASE_S = 60.0
HEARTBEAT_EVERY_S = 15.0
BACKOFF_BASE_S = 5.0
BACKOFF_CAP_S = 900.0


class JobCancelled(Exception):
    """Raised at a checkpoint once cancellation has been requested."""


class JobDeferred(Exception):
    """Not a failure: put the job back, attempt refunded, to run after `delay_s`.

    Raised by an executor that yielded the model to more important work, or that
    found a dependency it needs down (so an outage does not march a backlog to
    the dead-letter queue).
    """

    def __init__(self, reason: str, *, delay_s: float = 0.0, yielded: bool = False):
        super().__init__(reason)
        self.reason = reason
        self.delay_s = delay_s
        self.yielded = yielded


class StaleRequeue(Exception):
    """Inputs changed under a REQUEUE/UPDATE operation: run again, commit nothing."""

    def __init__(self, decision):
        super().__init__(decision.detail)
        self.decision = decision


@dataclass
class ExecutorResult:
    status: JobStatus = JobStatus.SUCCEEDED
    #: What the blocking endpoint returns and the `done` frame carries.
    result: dict[str, Any] = field(default_factory=dict)
    #: What the result IS, for provenance: {"type": "artifact", "id": "..."}.
    result_ref: dict[str, Any] | None = None
    validation_status: str | None = None
    #: Provenance fields beyond what the context already knows.
    provenance: dict[str, Any] | None = None
    #: Emit the `done` frame. Off for executors that emit their own terminal frame.
    emit_done: bool = True


class CancelToken:
    def __init__(self) -> None:
        self._event = threading.Event()
        self.reason: str | None = None

    def set(self, reason: str = "cancelled") -> None:
        self.reason = reason
        self._event.set()

    def is_set(self) -> bool:
        return self._event.is_set()


@dataclass
class ModelTarget:
    provider: str          # "ollama" | "external"
    model: str
    dependency: str        # health / breaker name
    level: DegradationLevel


_current: contextvars.ContextVar["JobContext | None"] = contextvars.ContextVar("orchestration_job", default=None)


def current() -> "JobContext | None":
    return _current.get()


class JobContext:
    """What an executor is given. Everything it needs; nothing it must not touch."""

    def __init__(self, job: dict[str, Any], op: registry.Operation, *, worker_id: str,
                 emitter: events.JobEmitter):
        self.job = job
        self.op = op
        self.tenant = TenantContext(**{k: v for k, v in (job.get("tenant") or {}).items()
                                       if k in TenantContext.__dataclass_fields__})
        self.payload: dict[str, Any] = dict(job.get("payload") or {})
        self.worker_id = worker_id
        self.emitter = emitter
        self.cancel = CancelToken()
        self.degradation: dict[str, Any] | None = None
        self.stale_decision: dict[str, Any] | None = None
        self.model_used: str | None = None
        self.model_override: str | None = None
        self.external_target: ModelTarget | None = None
        #: Set when a matter's content is rendered into one of this job's
        #: prompts (`llm/governance.mark_matter_content`), and the routing
        #: decision the adapter then took for it.
        self.matter_content: dict[str, Any] | None = None
        self.matter_routing: Any = None
        #: Set by the watchdog when the deadline passes: the cancel token fires,
        #: and the job ends as a timeout rather than a cancellation.
        self.timed_out = False
        #: Set when the process is shutting down: the job is handed back to the
        #: queue rather than recorded as cancelled.
        self.shutdown = False
        self._last_beat = time.monotonic()
        from Backend.orchestration.cost import UsageAccumulator

        self.usage = UsageAccumulator()

    # -- identity used by the model gate --------------------------------------

    @property
    def gate_priority(self) -> int:
        return int(self.job["gate_priority"])

    @property
    def gate_rank(self) -> int:
        return int(self.job.get("gate_rank") or 0)

    @property
    def job_uid(self) -> str:
        return str(self.job["job_uid"])

    @property
    def profile(self) -> ResourceProfile:
        raw = self.job.get("resource_profile") or {}
        return ResourceProfile(**{k: v for k, v in raw.items() if k in ResourceProfile.__dataclass_fields__})

    # -- progress ---------------------------------------------------------------

    def emit(self, event: str, data: dict[str, Any] | None = None) -> None:
        self.emitter.emit(event, data)

    def stage(self, name: str, **data: Any) -> None:
        self.checkpoint()
        self.emit("stage", {"stage": name, **data})

    def token(self, text: str, **extra: Any) -> None:
        self.checkpoint(heartbeat_only=True)
        self.emitter.token(text, **extra)

    @contextmanager
    def task(self, name: str) -> Iterator[None]:
        task_id = store.start_task(self.job["id"], name)
        try:
            yield
        except BaseException as exc:
            store.end_task(task_id, "failed", {"error": f"{type(exc).__name__}: {exc}"[:500]})
            raise
        store.end_task(task_id, "succeeded")

    # -- control ----------------------------------------------------------------

    def checkpoint(self, *, heartbeat_only: bool = False) -> None:
        """Honour cancellation and deadlines; renew the lease when it is due.

        An in-process cancel is seen immediately (the token). A cancel requested
        through another process, a lost lease and an expired deadline are seen at
        the next heartbeat, at most HEARTBEAT_EVERY_S later.
        """
        if self.cancel.is_set():
            if self.timed_out:
                raise OrchestrationError("timeout", self.cancel.reason)
            raise JobCancelled(self.cancel.reason or "cancelled")
        now = time.monotonic()
        if now - self._last_beat < HEARTBEAT_EVERY_S:
            return
        self._last_beat = now
        beat = store.heartbeat(self.job["id"], self.worker_id, LEASE_S)
        if beat is None:
            raise JobCancelled("this worker no longer holds the job")
        self.adopt_priority(beat)
        if beat.get("cancel_requested"):
            self.cancel.set(beat.get("cancel_reason") or "cancelled")
            raise JobCancelled(self.cancel.reason or "cancelled")
        deadline = beat.get("deadline_at")
        if deadline and deadline < datetime.now(timezone.utc):
            raise OrchestrationError("timeout", f"{self.op.name} exceeded its {self.op.timeout_s:.0f}s limit.")

    def adopt_priority(self, beat: dict[str, Any]) -> None:
        """A promotion made by another process reaches this job at its next heartbeat."""
        if beat.get("gate_priority") is None:
            return
        new = (int(beat["gate_priority"]), int(beat.get("gate_rank") or 0))
        if new < (self.gate_priority, self.gate_rank):
            self.job["gate_priority"], self.job["gate_rank"] = new

    def degrade(self, level: DegradationLevel, reason: str) -> None:
        """Record that the result came from a lower rung of the ladder (§23)."""
        if self.degradation is None or int(level) > int(self.degradation["level"]):
            self.degradation = {"level": int(level), "name": level.name.lower(), "reason": reason}
            self.emit("degradation", self.degradation)

    def reauthorize(self) -> None:
        """Re-check, from the database, that the job's user may still do this.

        Run at the start and again at the commit point: a membership suspended,
        an assignment ended or a grant revoked while the job ran stops the write.
        The refreshed principal replaces the one the executor's service calls use.
        """
        from Backend.authz.principal import replace_current
        from Backend.orchestration import control_plane

        principal = control_plane.principal_for(self.tenant)
        if principal.kind == "anonymous":
            raise OrchestrationError("permission_denied", "Access to this workspace has ended.")
        replace_current(principal)
        if self.op.authorize:
            self.op.authorize(self.tenant, self.payload)

    def before_commit(self) -> None:
        """The last moment a job can be stopped. Call immediately before any write.

        Checks cancellation, re-authorizes the job's user, re-checks the inputs'
        versions against the snapshot (§25) and moves the job to COMMITTING by
        compare-and-set. After this a cancel is refused — and if the process dies
        here the job is dead-lettered for review rather than retried, because it
        may already have written.
        """
        self.checkpoint()
        self.reauthorize()
        from Backend.orchestration import versions

        decision = versions.check(self.op, self.job, self.tenant, phase="commit")
        if decision.changed:
            self.stale_decision = decision.as_dict()
            if decision.action == "cancel":
                raise OrchestrationError("stale_input", decision.detail)
            if decision.action == "requeue":
                raise StaleRequeue(decision)
        if not store.begin_commit(self.job["id"], self.worker_id):
            fresh = store.get_job(self.job["id"]) or {}
            reason = fresh.get("cancel_reason") or "cancelled before it could be saved"
            raise JobCancelled(reason)
        self.job["status"] = JobStatus.COMMITTING.value

    # -- the model -------------------------------------------------------------

    def model_targets(self) -> list[ModelTarget]:
        from Backend.orchestration.resources import get_resources

        return get_resources().model_targets(self.tenant, self.profile)


@contextmanager
def bound(ctx: JobContext) -> Iterator[JobContext]:
    token = _current.set(ctx)
    try:
        yield ctx
    finally:
        _current.reset(token)


# ---------------------------------------------------------------------------
# Running jobs in this process
# ---------------------------------------------------------------------------

_running: dict[int, JobContext] = {}
_completion: dict[int, threading.Event] = {}
_outcomes: dict[int, dict[str, Any]] = {}
_registry_lock = threading.Lock()


def completion_event(job_id: int) -> threading.Event:
    with _registry_lock:
        ev = _completion.get(job_id)
        if ev is None:
            ev = _completion[job_id] = threading.Event()
        return ev


def outcome(job_id: int) -> dict[str, Any] | None:
    with _registry_lock:
        return _outcomes.get(job_id)


def cancel_in_process(job_id: int, reason: str) -> bool:
    with _registry_lock:
        ctx = _running.get(job_id)
    if ctx:
        ctx.cancel.set(reason)
        return True
    return False


def promote_in_process(job_id: int, gate_priority: int, gate_rank: int = 0) -> bool:
    """A job running here was promoted: its gate ticket and yield checks follow."""
    with _registry_lock:
        ctx = _running.get(job_id)
    if ctx is None:
        return False
    if (gate_priority, gate_rank) < (ctx.gate_priority, ctx.gate_rank):
        ctx.job["gate_priority"], ctx.job["gate_rank"] = gate_priority, gate_rank
    try:
        from Backend.llm.scheduler import get_gate

        get_gate().promote(ctx.job_uid, gate_priority, gate_rank)
    except Exception:  # promotion is an improvement, never a failure
        log.debug("gate promotion failed for job %s", job_id, exc_info=True)
    return True


def running_job_ids() -> list[int]:
    with _registry_lock:
        return list(_running)


def _backoff_s(attempts: int) -> float:
    base = min(BACKOFF_CAP_S, BACKOFF_BASE_S * (2 ** max(0, attempts - 1)))
    return base * (0.5 + random.random())  # full jitter


def execute_job(job_id: int, worker_id: str) -> str:
    """Run one job to a terminal (or requeued) state. Returns the status it ended in."""
    op_row = store.get_job(job_id)
    if not op_row:
        return "missing"
    op = registry.get(op_row["operation"])
    claimed = store.claim(job_id, worker_id, LEASE_S, deadline_s=op.timeout_s)
    if not claimed:
        return "not_claimed"

    emitter = events.JobEmitter(claimed["id"], claimed["workflow_id"], str(claimed["job_uid"]))
    ctx = JobContext(claimed, op, worker_id=worker_id, emitter=emitter)
    with _registry_lock:
        _running[job_id] = ctx
    started = time.monotonic()
    wait_ms = 0.0
    if claimed.get("queued_at") or claimed.get("created_at"):
        ref = claimed.get("queued_at") or claimed["created_at"]
        wait_ms = max(0.0, (claimed["started_at"] - ref).total_seconds() * 1000.0)

    final_status = "failed"
    from Backend.auth.context import reset_context, set_context
    from Backend.orchestration import control_plane

    identity_token = None
    principal_scope = None
    try:
        identity_token = set_context(control_plane.identity_for(ctx.tenant))
        # The job runs as the user who asked for it (or as the platform, for
        # platform work) — re-validated now, not trusted from admission.
        from Backend.authz.principal import acting_as

        principal_scope = acting_as(control_plane.principal_for(ctx.tenant))
        principal_scope.__enter__()
        audit.record(AuditEventType.JOB_STARTED, organization_id=ctx.tenant.organization_id,
                     actor_id=ctx.tenant.user_id, resource_type="job", resource_id=ctx.job_uid,
                     job_id=job_id, request_id=claimed.get("request_id"),
                     metadata={"operation": op.name, "attempt": claimed["attempts"], "worker": worker_id})
        if not ctx.tenant.system:
            ctx.reauthorize()
        elif op.authorize:
            op.authorize(ctx.tenant, ctx.payload)

        from Backend.orchestration import versions
        from Backend.orchestration.resources import get_resources

        decision = versions.check(op, claimed, ctx.tenant, phase="start")
        if decision.changed:
            ctx.stale_decision = decision.as_dict()
            audit.record(AuditEventType.STALE_JOB_DECISION, organization_id=ctx.tenant.organization_id,
                         resource_type="job", resource_id=ctx.job_uid, job_id=job_id,
                         metadata=ctx.stale_decision)
            if decision.action == "cancel":
                raise OrchestrationError("stale_input", decision.detail)
            if decision.action == "requeue":
                final_status = _requeue_stale(ctx, claimed, decision, "inputs changed; requeued against the new version")
                return final_status
            if decision.action == "update" and decision.new_payload is not None:
                ctx.payload = decision.new_payload

        from Backend.config import get_settings
        from Backend.db import statement_timeout
        from Backend.orchestration.contracts import QueueClass

        heavy_ms = get_settings().heavy_statement_timeout_seconds * 1000 if op.queue_class is QueueClass.HEAVY else None
        with get_resources().acquire(ctx.profile, timeout_s=min(op.timeout_s, 120.0)):
            with bound(ctx), statement_timeout(heavy_ms):
                result = op.executor(ctx) if op.executor else ExecutorResult()

        if result.status in (JobStatus.SUCCEEDED, JobStatus.DEGRADED) and ctx.degradation and \
                ctx.degradation["level"] > int(DegradationLevel.FULL):
            result.status = JobStatus.DEGRADED

        final_status = _finish_success(ctx, result, wait_ms=wait_ms, exec_ms=(time.monotonic() - started) * 1000.0)
        return final_status
    except StaleRequeue as exc:
        decision = exc.decision
        ctx.stale_decision = decision.as_dict()
        audit.record(AuditEventType.STALE_JOB_DECISION, organization_id=ctx.tenant.organization_id,
                     resource_type="job", resource_id=ctx.job_uid, job_id=job_id, metadata=ctx.stale_decision)
        final_status = _requeue_stale(ctx, claimed, decision, "inputs changed before commit; requeued")
        return final_status
    except JobDeferred as exc:
        with db_cursor(commit=True) as cur:
            store.requeue(cur, claimed, reset_attempt=True, reason=exc.reason, delay_s=exc.delay_s)
        ctx.emit("stage", {"stage": "yielded" if exc.yielded else "deferred", "reason": exc.reason,
                           "retry_in_s": round(exc.delay_s, 1)})
        final_status = "yielded" if exc.yielded else "deferred"
        return final_status
    except JobCancelled as exc:
        if ctx.shutdown and ctx.job.get("status") != JobStatus.COMMITTING.value:
            with db_cursor(commit=True) as cur:
                store.requeue(cur, claimed, reset_attempt=True, reason="handed back at shutdown")
            final_status = "released"
            return final_status
        if ctx.timed_out:
            final_status = _finish_failure(ctx, OrchestrationError("timeout", str(exc)), cancelled=False,
                                           wait_ms=wait_ms, exec_ms=(time.monotonic() - started) * 1000.0)
            return final_status
        final_status = _finish_failure(ctx, OrchestrationError("cancelled", str(exc)), cancelled=True,
                                       wait_ms=wait_ms, exec_ms=(time.monotonic() - started) * 1000.0)
        return final_status
    except Exception as exc:
        err = classify_exception(exc)
        if err.code == "internal":
            log.exception("Job %s (%s) failed", job_id, op.name)
        final_status = _finish_failure(ctx, err, cancelled=False, wait_ms=wait_ms,
                                       exec_ms=(time.monotonic() - started) * 1000.0)
        return final_status
    finally:
        with _registry_lock:
            _running.pop(job_id, None)
        if principal_scope is not None:
            principal_scope.__exit__(None, None, None)
        if identity_token is not None:
            reset_context(identity_token)
        emitter.close()
        completion_event(job_id).set()


def _requeue_stale(ctx: JobContext, claimed: dict[str, Any], decision, reason: str) -> str:
    """REQUEUE against the new version — or, if a job for that version already
    exists, stand down as superseded rather than run the same work twice."""
    import psycopg2

    new_key = None
    if ctx.op.dedupe_key and decision.new_payload is not None:
        new_key = ctx.op.dedupe_key(decision.new_payload, ctx.tenant)
    if new_key and ctx.op.dedupe_scope == "forever":
        from Backend.db import fetch_one

        if fetch_one("SELECT 1 AS x FROM orch_jobs WHERE dedupe_key = %s AND id <> %s LIMIT 1", [new_key, claimed["id"]]):
            return _finish_failure(ctx, OrchestrationError("stale_input", "Superseded: a job for the new version already exists."),
                                   cancelled=True, wait_ms=0.0, exec_ms=0.0)
    try:
        with db_cursor(commit=True) as cur:
            store.requeue(cur, claimed, reset_attempt=True, version_snapshot=decision.new_snapshot,
                          payload=decision.new_payload, reason=reason, dedupe_key=new_key)
    except psycopg2.errors.UniqueViolation:
        return _finish_failure(ctx, OrchestrationError("stale_input", "Superseded: a job for the new version already exists."),
                               cancelled=True, wait_ms=0.0, exec_ms=0.0)
    ctx.emit("stage", {"stage": "requeued", "reason": decision.detail})
    return "requeued"


def shutdown_in_process(reason: str = "shutdown") -> int:
    """Ask every job running here to hand itself back to the queue."""
    with _registry_lock:
        contexts = list(_running.values())
    for ctx in contexts:
        ctx.shutdown = True
        ctx.cancel.set(reason)
    return len(contexts)


def _finish_success(ctx: JobContext, result: ExecutorResult, *, wait_ms: float, exec_ms: float) -> str:
    from Backend.orchestration import cost, provenance, workflow_engine

    job = ctx.job
    status = result.status
    cost.persist(ctx)
    with db_cursor(commit=True) as cur:
        ok = store.finish(cur, job, status=status, result=result.result,
                          validation_status=result.validation_status, degradation=ctx.degradation,
                          stale_decision=ctx.stale_decision,
                          error_code="validation_failed" if status is JobStatus.VALIDATION_FAILED else None)
        if not ok:
            # The lease was lost (watchdog or another worker). Nothing more to record.
            return "lease_lost"
        store.update_operation_stats(cur, ctx.op.name, wait_ms=wait_ms, exec_ms=exec_ms,
                                     tokens=ctx.usage.tokens_in + ctx.usage.tokens_out)
        is_ai = ctx.op.grounding is not GroundingKind.NONE
        if is_ai and result.result_ref:
            provenance.record(cur, ctx, result)
        if status is JobStatus.VALIDATION_FAILED:
            event = AuditEventType.AI_RESULT_REJECTED
        elif is_ai:
            event = AuditEventType.AI_RESULT_GENERATED
        else:
            event = AuditEventType.JOB_SUCCEEDED
        audit.write(cur, event, organization_id=ctx.tenant.organization_id, actor_id=ctx.tenant.user_id,
                    resource_type=(result.result_ref or {}).get("type") or "job",
                    resource_id=(result.result_ref or {}).get("id") or ctx.job_uid,
                    request_id=job.get("request_id"), job_id=job["id"],
                    metadata={"operation": ctx.op.name, "status": status.value,
                              "validation_status": result.validation_status, "model": ctx.model_used,
                              "degradation": ctx.degradation})
        if ctx.degradation:
            audit.write(cur, AuditEventType.DEGRADED_RESULT, organization_id=ctx.tenant.organization_id,
                        resource_type="job", resource_id=ctx.job_uid, job_id=job["id"], metadata=ctx.degradation)
        workflow_engine.on_job_finished(cur, job, status, result.result)

    outcome_row = {"status": status.value, "result": result.result, "degradation": ctx.degradation,
                   "validation_status": result.validation_status}
    with _registry_lock:
        _outcomes[job["id"]] = outcome_row
    if result.emit_done:
        if status is JobStatus.VALIDATION_FAILED:
            ctx.emit("error", {"code": "validation_failed",
                               "message": (result.result or {}).get("message") or
                               "The result could not be supported by the source material.",
                               **{k: v for k, v in (result.result or {}).items() if k != "message"}})
        else:
            ctx.emit("done", result.result)
    return status.value


def _finish_failure(ctx: JobContext, err: OrchestrationError, *, cancelled: bool, wait_ms: float,
                    exec_ms: float) -> str:
    from Backend.orchestration import cost, workflow_engine

    job = ctx.job
    cost.persist(ctx)
    detached = job.get("execution_mode") == ExecutionMode.DETACHED.value
    committing = job.get("status") == JobStatus.COMMITTING.value
    fresh = store.get_job(job["id"]) or job
    job["locked_by"] = fresh.get("locked_by", job.get("locked_by"))

    with db_cursor(commit=True) as cur:
        if cancelled or err.code == "stale_input":
            # A stale CANCEL decision (§25) is a cancellation, not a failure: the
            # job did nothing wrong, the world moved on under it.
            status = JobStatus.CANCELLED
            ok = store.finish(cur, job, status=status, error_code="cancelled" if cancelled else "stale_input",
                              error_detail=err.detail, stale_decision=ctx.stale_decision)
            event = AuditEventType.JOB_CANCELLED
        elif committing and err.code not in ("stale_input", "cancelled"):
            # Possibly half-written: never retried automatically.
            status = JobStatus.DEAD_LETTER
            ok = store.finish(cur, job, status=status, error_code="commit_interrupted", error_detail=err.detail)
            event = AuditEventType.JOB_DEAD_LETTERED
        elif err.retryable and detached and job["attempts"] < job["max_attempts"]:
            store.schedule_retry(cur, job, delay_s=_backoff_s(job["attempts"]), error_code=err.code,
                                 error_detail=err.detail)
            audit.write(cur, AuditEventType.JOB_FAILED, organization_id=ctx.tenant.organization_id,
                        resource_type="job", resource_id=ctx.job_uid, job_id=job["id"],
                        metadata={"operation": ctx.op.name, "code": err.code, "retrying": True,
                                  "attempt": job["attempts"]})
            ctx.emit("stage", {"stage": "retrying", "code": err.code, "attempt": job["attempts"]})
            with _registry_lock:
                _outcomes[job["id"]] = {"status": "retrying", "error": err.as_dict()}
            return "retrying"
        elif err.retryable and detached:
            status = JobStatus.DEAD_LETTER
            ok = store.finish(cur, job, status=status, error_code=err.code, error_detail=err.detail)
            event = AuditEventType.JOB_DEAD_LETTERED
        else:
            status = JobStatus.FAILED
            ok = store.finish(cur, job, status=status, error_code=err.code, error_detail=err.detail,
                              stale_decision=ctx.stale_decision, degradation=ctx.degradation)
            event = AuditEventType.JOB_FAILED
        if not ok:
            return "lease_lost"
        store.update_operation_stats(cur, ctx.op.name, wait_ms=wait_ms, exec_ms=exec_ms,
                                     tokens=ctx.usage.tokens_in + ctx.usage.tokens_out)
        audit.write(cur, event, organization_id=ctx.tenant.organization_id, actor_id=ctx.tenant.user_id,
                    resource_type="job", resource_id=ctx.job_uid, request_id=job.get("request_id"),
                    job_id=job["id"], metadata={"operation": ctx.op.name, "code": err.code,
                                                "detail": err.detail[:500]})
        workflow_engine.on_job_finished(cur, job, status, None)

    with _registry_lock:
        _outcomes[job["id"]] = {"status": status.value, "error": err.as_dict()}
    ctx.emit("error", err.as_dict())
    return status.value


# ---------------------------------------------------------------------------
# Attached execution
# ---------------------------------------------------------------------------

def start_thread(job_id: int, worker_id: str) -> threading.Thread:
    """Run an attached job on its own thread, independent of any connection."""
    completion_event(job_id)
    thread = threading.Thread(target=execute_job, args=(job_id, worker_id), name=f"job-{job_id}", daemon=True)
    thread.start()
    return thread


def wait_for(job_id: int, timeout_s: float | None) -> dict[str, Any]:
    """Block until an attached job finishes in this process; fall back to Postgres."""
    completion_event(job_id).wait(timeout_s)
    found = outcome(job_id)
    if found:
        return found
    row = store.get_job(job_id) or {}
    return {"status": row.get("status"), "result": row.get("result"),
            "error": {"code": row.get("error_code"), "message": row.get("error_detail")} if row.get("error_code") else None,
            "degradation": row.get("degradation"), "validation_status": row.get("validation_status")}


def call_on_job(fn: Callable[[JobContext], Any]) -> Any:
    ctx = current()
    return fn(ctx) if ctx else None
