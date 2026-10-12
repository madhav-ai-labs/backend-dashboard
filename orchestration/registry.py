"""One declaration per operation — the only thing the Request Manager reads.

Adding a feature to the platform means adding an `Operation` here (usually from
`orchestration/operations/<feature>.py`). It never means touching a queue, a pool,
a quota or a scheduler: those all read the declaration.
"""
from __future__ import annotations

import hashlib
import inspect
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Callable

from Backend.orchestration.contracts import (
    DegradationLevel,
    ExecutionMode,
    GroundingKind,
    PriorityClass,
    QueueClass,
    ResourceProfile,
    SLOClass,
    StalePolicy,
    TenantContext,
)

if TYPE_CHECKING:  # pragma: no cover
    from Backend.orchestration.runtime import ExecutorResult, JobContext


@dataclass(frozen=True)
class WorkflowStep:
    """One node of a multi-job workflow (§3)."""

    key: str
    operation: str
    payload: dict[str, Any] = field(default_factory=dict)
    depends_on: tuple[str, ...] = ()


@dataclass(frozen=True)
class Operation:
    name: str
    feature: str
    queue_class: QueueClass
    mode: ExecutionMode
    slo_class: SLOClass
    #: Where the platform starts; `priority.compute` may raise it to URGENT or
    #: demote it for abuse. Clients never influence it.
    priority_class: PriorityClass = PriorityClass.NORMAL
    #: For work that belongs between the §14 classes on the model gate — e.g.
    #: on-demand healing at P2, below a person's background work.
    gate_priority_override: int | None = None
    grounding: GroundingKind = GroundingKind.NONE
    stale_policy: StalePolicy = StalePolicy.NONE
    #: Which version resolvers snapshot this operation's inputs (§24).
    version_inputs: tuple[str, ...] = ()
    resource_profile: ResourceProfile | Callable[[dict[str, Any]], ResourceProfile] = ResourceProfile()
    timeout_s: float = 300.0
    max_attempts: int = 3
    #: Detached jobs not started within this long expire rather than run late.
    queue_ttl_s: float = 86_400.0
    #: Dependencies without which nothing useful can be produced — admission
    #: refuses early (proactive degradation, §22) instead of queuing doomed work.
    hard_requires: tuple[str, ...] = ()
    #: Dependencies whose loss only degrades the result.
    soft_requires: tuple[str, ...] = ()
    #: The ladder levels this operation actually implements (§23).
    ladder: tuple[DegradationLevel, ...] = (DegradationLevel.FULL, DegradationLevel.CONTROLLED_FAILURE)
    #: Synchronous checks and normalisation before a job exists. Raise
    #: OrchestrationError('invalid_input' | 'not_found' | ...).
    validate: Callable[[dict[str, Any], TenantContext], dict[str, Any]] | None = None
    #: Permission check, run at admission AND again at execution (§32).
    authorize: Callable[[TenantContext, dict[str, Any]], None] | None = None
    executor: Callable[["JobContext"], "ExecutorResult"] | None = None
    #: A multi-job operation: the steps its workflow consists of.
    workflow: Callable[[dict[str, Any], TenantContext], list[WorkflowStep]] | None = None
    #: Operation-level exactly-once key (e.g. heal one case once per version).
    dedupe_key: Callable[[dict[str, Any], TenantContext], str | None] | None = None
    #: "forever": a finished job with the key IS the answer (healing, per source
    #: version). "active": the key only blocks a duplicate while a job with it is
    #: still queued or running — a later request may run the work again (a
    #: research preset regenerated after its source changed).
    dedupe_scope: str = "forever"
    #: A workflow step, never submitted on its own.
    internal: bool = False
    #: Restricted to organisation owners/admins (drills, operator tooling).
    admin_only: bool = False
    #: Refresh inputs when a REQUEUE/UPDATE stale decision is taken.
    refresh_payload: Callable[[dict[str, Any], TenantContext], dict[str, Any]] | None = None
    #: Retrieval method recorded in provenance for AI results.
    retrieval_method: str | None = None
    #: Whether this operation's prompts carry a matter's content, and if so
    #: where they may be sent: `none`, `local_only` or `policy`
    #: (`llm/governance.route`). Rendering a context pack marks the job whatever
    #: is declared here; declaring it lets admission and the contracts check
    #: know before the job runs.
    matter_content: str = "none"

    def profile_for(self, payload: dict[str, Any]) -> ResourceProfile:
        rp = self.resource_profile
        return rp(payload) if callable(rp) else rp

    @property
    def pipeline_version(self) -> str:
        """Hash of the executor's source — a code change moves it without anyone remembering to."""
        target = self.executor or self.workflow
        try:
            source = inspect.getsource(target) if target else self.name
        except (OSError, TypeError):
            source = self.name
        return hashlib.sha256(f"{self.name}\x1f{source}".encode("utf-8")).hexdigest()[:16]

    def missing_declarations(self) -> list[str]:
        """What the contracts check requires every operation to state."""
        missing = []
        if not (self.executor or self.workflow):
            missing.append("executor or workflow")
        if self.executor and self.workflow:
            missing.append("exactly one of executor / workflow")
        if self.grounding is GroundingKind.EVIDENCE_GROUNDED and self.queue_class is not QueueClass.AI:
            missing.append("evidence-grounded operations run on the AI pool")
        if self.version_inputs and self.stale_policy is StalePolicy.NONE:
            missing.append("a stale policy for its version inputs")
        if self.stale_policy is not StalePolicy.NONE and not self.version_inputs:
            missing.append("version inputs for its stale policy")
        if self.stale_policy in (StalePolicy.REQUEUE, StalePolicy.UPDATE) and not self.refresh_payload:
            missing.append("refresh_payload for REQUEUE/UPDATE")
        if DegradationLevel.CONTROLLED_FAILURE not in self.ladder:
            missing.append("a controlled-failure rung")
        if self.timeout_s <= 0 or self.max_attempts < 1:
            missing.append("a positive timeout and retry budget")
        if self.matter_content not in ("none", "local_only", "policy"):
            missing.append("a matter_content declaration of none, local_only or policy")
        if self.matter_content != "none" and not (self.authorize or self.internal):
            missing.append("an authorize hook: it reads a matter's content")
        return missing


_REGISTRY: dict[str, Operation] = {}


def register(operation: Operation) -> Operation:
    if operation.name in _REGISTRY and _REGISTRY[operation.name] is not operation:
        raise ValueError(f"operation {operation.name!r} is already registered")
    _REGISTRY[operation.name] = operation
    return operation


def get(name: str) -> Operation:
    load_operations()
    try:
        return _REGISTRY[name]
    except KeyError:
        from Backend.orchestration.contracts import OrchestrationError

        raise OrchestrationError("invalid_input", f"Unknown operation '{name}'.") from None


def all_operations() -> list[Operation]:
    load_operations()
    return sorted(_REGISTRY.values(), key=lambda o: o.name)


_loaded = False


def load_operations() -> None:
    """Import every operations module once, which registers its declarations."""
    global _loaded
    if _loaded:
        return
    _loaded = True
    import Backend.orchestration.operations  # noqa: F401  (registers on import)
