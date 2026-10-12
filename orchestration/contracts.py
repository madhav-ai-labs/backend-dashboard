"""Stage 0 — the contracts every other orchestration module speaks.

Deliberately dependency-free: no database, no FastAPI, no model. Changing a
value here is a schema change for the whole platform, so each enum states what it
means rather than leaving it to the code that happens to use it.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from enum import Enum
from typing import Any


class _StrEnum(str, Enum):
    def __str__(self) -> str:  # so f-strings and JSON read as the plain value
        return self.value


# ---------------------------------------------------------------------------
# Where and how work runs
# ---------------------------------------------------------------------------

class QueueClass(_StrEnum):
    """Which worker pool executes a job (§8). Pools scale and fail independently."""

    FAST = "fast"    # small, bounded, no model
    AI = "ai"        # anything that calls a model
    HEAVY = "heavy"  # long database or file work: corpus search, extraction, export


class ExecutionMode(_StrEnum):
    """How the caller relates to the job.

    INTERACTIVE  never becomes a job — a cheap read, admission-controlled only by
                 rate limits (§8).
    ATTACHED     a durable job that starts at once on the request that asked for
                 it; the request's response is a live VIEW of the job, so a
                 disconnect closes the view and the job runs on.
    DETACHED     202 Accepted; queued, scheduled, executed by a pool; followed
                 through durable job events.
    """

    INTERACTIVE = "interactive"
    ATTACHED = "attached"
    DETACHED = "detached"


class PriorityClass(_StrEnum):
    """Platform-computed priority (§14). Never accepted from a client."""

    INTERACTIVE = "interactive"
    URGENT = "urgent"
    NORMAL = "normal"
    BACKGROUND = "background"
    BULK = "bulk"


#: Order, most important first. Used for comparisons and abuse demotion.
PRIORITY_ORDER: tuple[PriorityClass, ...] = (
    PriorityClass.INTERACTIVE,
    PriorityClass.URGENT,
    PriorityClass.NORMAL,
    PriorityClass.BACKGROUND,
    PriorityClass.BULK,
)

#: (gate priority, gate rank) in `llm/scheduler.py`. The P0–P3 gate is the one
#: model scheduler; a class only decides where in it a job waits. URGENT and
#: NORMAL share P0 — both are a person waiting — and rank puts URGENT first.
GATE_MAPPING: dict[PriorityClass, tuple[int, int]] = {
    PriorityClass.INTERACTIVE: (0, 0),
    PriorityClass.URGENT: (0, 0),
    PriorityClass.NORMAL: (0, 1),
    PriorityClass.BACKGROUND: (1, 0),
    PriorityClass.BULK: (3, 0),
}


def demote(priority: PriorityClass) -> PriorityClass:
    """One class less important — abuse demotion (§10) never rejects."""
    index = PRIORITY_ORDER.index(priority)
    return PRIORITY_ORDER[min(index + 1, len(PRIORITY_ORDER) - 1)]


class SLOClass(_StrEnum):
    """What a caller is promised (§12). Targets live in `SLO_TARGETS`."""

    INTERACTIVE = "interactive"
    ATTACHED_AI = "attached_ai"
    ATTACHED_HEAVY = "attached_heavy"
    BACKGROUND = "background"
    BULK = "bulk"


@dataclass(frozen=True)
class SLOTarget:
    #: The longest a job of this class should wait to START.
    max_queue_wait_s: float
    #: Beyond this estimated wait an attached request is refused (503) rather
    #: than left hanging; None = always admitted to a slower lane.
    reject_above_wait_s: float | None
    max_execution_s: float | None


SLO_TARGETS: dict[SLOClass, SLOTarget] = {
    SLOClass.INTERACTIVE: SLOTarget(0.2, 0.2, 0.2),
    SLOClass.ATTACHED_AI: SLOTarget(10.0, 180.0, 600.0),
    SLOClass.ATTACHED_HEAVY: SLOTarget(5.0, 60.0, 240.0),
    SLOClass.BACKGROUND: SLOTarget(600.0, None, 900.0),
    SLOClass.BULK: SLOTarget(86_400.0, None, 900.0),
}


# ---------------------------------------------------------------------------
# Lifecycle
# ---------------------------------------------------------------------------

class JobStatus(_StrEnum):
    CREATED = "created"
    QUEUED = "queued"
    RUNNING = "running"
    #: Internal: the domain write is under way. Cancellation is no longer
    #: possible, and a crash here is never retried blindly (it could write twice).
    COMMITTING = "committing"
    RETRYING = "retrying"
    SUCCEEDED = "succeeded"
    #: Succeeded with a caveat the user must see — weak evidence, fallback model,
    #: cached result (§26).
    DEGRADED = "degraded"
    #: An evidence-grounded result that failed validation. Never a success.
    VALIDATION_FAILED = "validation_failed"
    FAILED = "failed"
    CANCELLED = "cancelled"
    EXPIRED = "expired"
    DEAD_LETTER = "dead_letter"


ACTIVE_JOB_STATUSES = frozenset({
    JobStatus.CREATED, JobStatus.QUEUED, JobStatus.RUNNING, JobStatus.COMMITTING, JobStatus.RETRYING,
})
TERMINAL_JOB_STATUSES = frozenset({
    JobStatus.SUCCEEDED, JobStatus.DEGRADED, JobStatus.VALIDATION_FAILED, JobStatus.FAILED,
    JobStatus.CANCELLED, JobStatus.EXPIRED, JobStatus.DEAD_LETTER,
})
SUCCESS_JOB_STATUSES = frozenset({JobStatus.SUCCEEDED, JobStatus.DEGRADED})


class WorkflowStatus(_StrEnum):
    CREATED = "created"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    PARTIALLY_FAILED = "partially_failed"
    FAILED = "failed"
    CANCELLED = "cancelled"


TERMINAL_WORKFLOW_STATUSES = frozenset({
    WorkflowStatus.SUCCEEDED, WorkflowStatus.PARTIALLY_FAILED, WorkflowStatus.FAILED, WorkflowStatus.CANCELLED,
})


class GroundingKind(_StrEnum):
    """§26 — whether a result must be validated against evidence before it counts."""

    NONE = "none"
    GENERATIVE = "generative"
    EVIDENCE_GROUNDED = "evidence_grounded"


class StalePolicy(_StrEnum):
    """§25 — what to do when a job's inputs changed while it waited or ran."""

    CANCEL = "cancel"
    REQUEUE = "requeue"
    UPDATE = "update"
    SNAPSHOT = "snapshot"
    NONE = "none"


class DependencyState(_StrEnum):
    AVAILABLE = "available"
    DEGRADED = "degraded"
    UNAVAILABLE = "unavailable"


class DegradationLevel(int, Enum):
    """§23 — the ladder. Each level is a deliberate code path, not an accident."""

    FULL = 1
    FALLBACK_MODEL = 2
    CACHED_RESULT = 3
    CORE_NON_AI = 4
    CONTROLLED_FAILURE = 5


# ---------------------------------------------------------------------------
# Resources
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class ResourceProfile:
    """What a job will need (§11). Estimated at submission, refined from actuals."""

    cpu: float = 0.5
    ram_gb: float = 0.25
    gpu: int = 0
    vram_gb: float = 0.0
    llm_tokens_est: int = 0
    db_connections: int = 1
    heavy_db_slots: int = 0
    embedding_slots: int = 0
    ocr_slots: int = 0
    external_api_quota: str | None = None
    estimated_duration_s: float = 1.0

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)

    @property
    def work_units(self) -> float:
        """One comparable number for weighted load (§18): CPU-seconds, GPU-heavy."""
        return max(0.01, self.estimated_duration_s * (self.cpu + 4.0 * self.gpu))


# ---------------------------------------------------------------------------
# Tenancy
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class TenantContext:
    """Who is asking, carried on every job (§32) and re-verified at execution."""

    organization_id: int
    user_id: int | None
    plan_type: str = "default"
    role: str | None = None
    matter_id: int | None = None
    case_uid: str | None = None
    #: A process acting for the platform (healing, drills), not a person.
    system: bool = False

    @property
    def org_key(self) -> str:
        return f"org:{self.organization_id}"

    @property
    def user_key(self) -> str:
        return f"user:{self.user_id}" if self.user_id is not None else f"org:{self.organization_id}:system"

    def with_case(self, *, matter_id: int | None = None, case_uid: str | None = None) -> "TenantContext":
        return TenantContext(
            self.organization_id, self.user_id, self.plan_type, self.role,
            matter_id if matter_id is not None else self.matter_id,
            case_uid if case_uid is not None else self.case_uid,
            self.system,
        )

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class ErrorSpec:
    code: str
    http_status: int
    retryable: bool
    user_message: str


ERRORS: dict[str, ErrorSpec] = {spec.code: spec for spec in (
    ErrorSpec("invalid_input", 422, False, "The request was not valid."),
    ErrorSpec("permission_denied", 403, False, "You do not have access to do that."),
    ErrorSpec("not_found", 404, False, "That item could not be found."),
    ErrorSpec("quota_exceeded", 429, False, "You have reached a usage limit. Please try again shortly."),
    ErrorSpec("admission_rejected", 503, True, "Madhav is at capacity right now. Please try again shortly."),
    ErrorSpec("dependency_unavailable", 503, True, "A service this needs is temporarily unavailable."),
    ErrorSpec("timeout", 504, True, "This took longer than allowed and was stopped."),
    ErrorSpec("validation_failed", 422, False, "The result could not be supported by the source material."),
    ErrorSpec("stale_input", 409, False, "The material changed while this was being prepared; nothing was applied."),
    ErrorSpec("cancelled", 409, False, "This was cancelled."),
    ErrorSpec("conflict", 409, False, "That request conflicts with an earlier one using the same key."),
    ErrorSpec("commit_interrupted", 500, False, "This was interrupted while being saved and needs review."),
    ErrorSpec("internal", 500, True, "Something went wrong."),
)}


class OrchestrationError(Exception):
    """A classified failure. The code decides retry, HTTP status and wording."""

    def __init__(self, code: str, detail: str | None = None, *, retry_after_s: float | None = None,
                 data: dict[str, Any] | None = None):
        if code not in ERRORS:
            raise ValueError(f"unknown error code {code!r}")
        self.code = code
        self.spec = ERRORS[code]
        self.detail = detail or self.spec.user_message
        self.retry_after_s = retry_after_s
        self.data = data or {}
        super().__init__(f"{code}: {self.detail}")

    @property
    def retryable(self) -> bool:
        return self.spec.retryable

    def as_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"code": self.code, "message": self.detail}
        if self.retry_after_s is not None:
            out["retry_after_s"] = round(self.retry_after_s, 1)
        if self.data:
            out.update(self.data)
        return out


def classify_exception(exc: BaseException) -> OrchestrationError:
    """Anything an executor raises, mapped onto the taxonomy."""
    if isinstance(exc, OrchestrationError):
        return exc
    name = type(exc).__name__
    text = str(exc)
    lowered = text.lower()
    # The classified error's `detail` is what the client is shown, so for the
    # three classes that come from infrastructure it is the taxonomy's own
    # sentence. The exception's text (a host, a table, a provider's reply) goes
    # to the log, where `_log_unclassified` puts it with the request reference.
    if name in {"ConnectError", "ConnectTimeout"} or "connection refused" in lowered:
        _log_unclassified("dependency_unavailable", exc)
        return OrchestrationError("dependency_unavailable")
    if name in {"ReadTimeout", "TimeoutError", "QueryCanceled"} or "statement timeout" in lowered:
        _log_unclassified("timeout", exc)
        return OrchestrationError("timeout")
    if name == "AccessDenied":
        # Authorization refused inside a job: never retried, and worded exactly
        # like the API's refusal (the reason stays in the audit stream).
        not_found = getattr(exc, "not_found", True)
        return OrchestrationError("not_found" if not_found else "permission_denied",
                                  getattr(exc, "public_detail", "Not found."))
    if name == "HTTPException":
        status = getattr(exc, "status_code", 500)
        detail = getattr(exc, "detail", text)
        message = detail if isinstance(detail, str) else str(detail)
        code = {400: "invalid_input", 403: "permission_denied", 404: "not_found", 409: "conflict",
                422: "invalid_input", 503: "dependency_unavailable"}.get(status, "internal")
        return OrchestrationError(code, message)
    _log_unclassified("internal", exc)
    return OrchestrationError("internal")


def _log_unclassified(code: str, exc: BaseException) -> None:
    import logging

    try:
        from Backend.security.errors import reference

        ref = reference() or "-"
    except Exception:       # pragma: no cover - logging must never be the failure
        ref = "-"
    logging.getLogger("madhav.orchestration").error(
        "job failed as %s [ref %s]: %s: %s", code, ref, type(exc).__name__, exc)


# ---------------------------------------------------------------------------
# Audit
# ---------------------------------------------------------------------------

class AuditEventType(_StrEnum):
    CASE_ACCESSED = "CASE_ACCESSED"
    CASE_SHARED = "CASE_SHARED"
    CASE_ASSIGNMENT_CHANGED = "CASE_ASSIGNMENT_CHANGED"
    DOCUMENT_UPLOADED = "DOCUMENT_UPLOADED"
    DOCUMENT_DELETED = "DOCUMENT_DELETED"
    DRAFT_CREATED = "DRAFT_CREATED"
    DRAFT_SHARED = "DRAFT_SHARED"
    AI_ANALYSIS_REQUESTED = "AI_ANALYSIS_REQUESTED"
    AI_RESULT_GENERATED = "AI_RESULT_GENERATED"
    AI_RESULT_REJECTED = "AI_RESULT_REJECTED"
    PERMISSION_CHANGED = "PERMISSION_CHANGED"
    ORGANIZATION_MEMBER_ADDED = "ORGANIZATION_MEMBER_ADDED"
    REQUEST_SUBMITTED = "REQUEST_SUBMITTED"
    JOB_STARTED = "JOB_STARTED"
    JOB_SUCCEEDED = "JOB_SUCCEEDED"
    JOB_FAILED = "JOB_FAILED"
    JOB_CANCELLED = "JOB_CANCELLED"
    JOB_DEAD_LETTERED = "JOB_DEAD_LETTERED"
    QUOTA_EXCEEDED = "QUOTA_EXCEEDED"
    ADMISSION_REJECTED = "ADMISSION_REJECTED"
    DEGRADED_RESULT = "DEGRADED_RESULT"
    STALE_JOB_DECISION = "STALE_JOB_DECISION"
    EXTERNAL_LLM_TRANSFER = "EXTERNAL_LLM_TRANSFER"
    MATTER_CONTEXT_ASSEMBLED = "MATTER_CONTEXT_ASSEMBLED"
    MATTER_CONTEXT_CHANGED = "MATTER_CONTEXT_CHANGED"
    MATTER_PROPOSAL_DECIDED = "MATTER_PROPOSAL_DECIDED"
    CIRCUIT_OPENED = "CIRCUIT_OPENED"
    AUTH_LOGIN = "AUTH_LOGIN"
    AUTH_LOGIN_FAILED = "AUTH_LOGIN_FAILED"
    AUTH_LOGOUT = "AUTH_LOGOUT"
    ACCOUNT_REGISTERED = "ACCOUNT_REGISTERED"
    PASSWORD_CHANGED = "PASSWORD_CHANGED"
    MFA_ENABLED = "MFA_ENABLED"
    MFA_DISABLED = "MFA_DISABLED"
    BACKUP_CODES_REGENERATED = "BACKUP_CODES_REGENERATED"
    SESSION_REVOKED = "SESSION_REVOKED"
    ACCOUNT_CLOSED = "ACCOUNT_CLOSED"
    PROFILE_UPDATED = "PROFILE_UPDATED"
    MATTER_CREATED = "MATTER_CREATED"
    DATA_DELETION_REQUESTED = "DATA_DELETION_REQUESTED"
    DATA_DELETION_BLOCKED = "DATA_DELETION_BLOCKED"
    DATA_DELETION_COMPLETED = "DATA_DELETION_COMPLETED"
    POLICY_ACCEPTED = "POLICY_ACCEPTED"
    REGISTRATION_FOR_EXISTING_ACCOUNT = "REGISTRATION_FOR_EXISTING_ACCOUNT"
    EMAIL_VERIFICATION_SENT = "EMAIL_VERIFICATION_SENT"
    EMAIL_VERIFIED = "EMAIL_VERIFIED"
    EMAIL_CHANGED = "EMAIL_CHANGED"
    ACCOUNT_DELETION_REQUESTED = "ACCOUNT_DELETION_REQUESTED"
    ACCOUNT_DELETION_CANCELLED = "ACCOUNT_DELETION_CANCELLED"
    ACCOUNT_DELETION_COMPLETED = "ACCOUNT_DELETION_COMPLETED"
    LEGACY = "LEGACY"


@dataclass
class EventRecord:
    """One frame of job progress — the unit the SSE view and reattach replay."""

    event: str
    data: dict[str, Any] = field(default_factory=dict)
    seq: int = 0
    durable: bool = True
