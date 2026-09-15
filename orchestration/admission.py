"""§12 / §13 — SLO-aware admission control and backpressure.

v2 asked "can we technically accept this?". This asks "can we accept this
without degrading the experience of everyone already being served?" — per
operation, from:

* **dependency health** (§22): if something the operation cannot work without is
  unavailable, refuse now instead of queueing doomed work;
* **database headroom**: refuse new heavy/AI work before the connection pool is
  exhausted, not after;
* **estimated queue wait** from `operation_stats` actuals and what is already
  ahead of it at its priority, compared with its SLO class;
* **queue depth** for background work: past a soft limit it is admitted into a
  slower lane (delayed), past a hard limit bulk work is refused.

An attached request that would wait beyond its SLO's ceiling gets a readable 503
with a Retry-After. Background work is never refused just for being slow — it is
exactly the work that can wait.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from Backend.config import get_settings
from Backend.orchestration import store
from Backend.orchestration.contracts import (
    SLO_TARGETS,
    DependencyState,
    ExecutionMode,
    OrchestrationError,
    PriorityClass,
    QueueClass,
    ResourceProfile,
)
from Backend.orchestration.priority import PriorityDecision
from Backend.orchestration.registry import Operation

#: Estimate used for an operation with no history yet.
DEFAULT_EXEC_S = {QueueClass.FAST: 1.0, QueueClass.AI: 60.0, QueueClass.HEAVY: 30.0}
DB_CONNECTION_RESERVE = 2


@dataclass
class AdmissionDecision:
    estimated_wait_s: float
    throttle_s: float = 0.0
    lane: str = "normal"

    def as_dict(self) -> dict[str, Any]:
        return {"estimated_wait_s": round(self.estimated_wait_s, 1), "throttle_s": round(self.throttle_s, 1),
                "lane": self.lane}


def _capacity(queue_class: QueueClass) -> float:
    from Backend.orchestration.resources import get_resources

    return get_resources().pool_capacity(queue_class)


def estimate_wait(cur, op: Operation, gate_priority: int) -> float:
    """Seconds this job would likely wait before starting."""
    cur.execute(
        """
        SELECT count(*) AS ahead FROM orch_jobs
        WHERE queue_class = %s AND status IN ('queued', 'running', 'committing', 'retrying')
          AND gate_priority <= %s
        """,
        [op.queue_class.value, gate_priority],
    )
    ahead = int(cur.fetchone()["ahead"])
    stats = store.operation_stats(op.name)
    exec_s = (float(stats["avg_exec_ms"]) / 1000.0) if stats and stats["samples"] else DEFAULT_EXEC_S[op.queue_class]
    capacity = max(1.0, _capacity(op.queue_class))
    # Work ahead beyond capacity queues; within capacity starts immediately.
    return max(0.0, (ahead - capacity + 1) * exec_s / capacity) if ahead >= capacity else 0.0


def admit(cur, op: Operation, priority: PriorityDecision, profile: ResourceProfile) -> AdmissionDecision:
    from Backend.orchestration.health import get_health

    health = get_health()
    for dep in op.hard_requires:
        if health.state(dep) is DependencyState.UNAVAILABLE:
            raise OrchestrationError(
                "dependency_unavailable",
                health.user_message(dep) or f"{op.name} needs {dep}, which is unavailable right now.",
                retry_after_s=30.0, data={"dependency": dep},
            )

    from Backend.db import pool_stats

    if op.queue_class in (QueueClass.AI, QueueClass.HEAVY) and op.mode is ExecutionMode.ATTACHED:
        pool = pool_stats()
        if pool["max"] and pool["in_use"] >= pool["max"] - DB_CONNECTION_RESERVE:
            raise OrchestrationError(
                "admission_rejected", "Madhav is handling a burst of requests. Please try again in a moment.",
                retry_after_s=2.0, data={"reason": "database_connection_headroom"},
            )

    target = SLO_TARGETS[op.slo_class]
    wait = estimate_wait(cur, op, priority.gate_priority_for(op))

    if op.mode is ExecutionMode.ATTACHED:
        if target.reject_above_wait_s is not None and wait > target.reject_above_wait_s:
            raise OrchestrationError(
                "admission_rejected",
                f"Madhav is at capacity — this would wait about {int(wait)}s. Please try again shortly.",
                retry_after_s=min(120.0, max(5.0, wait / 2)), data={"estimated_wait_s": round(wait, 1)},
            )
        return AdmissionDecision(wait)

    settings = get_settings()
    soft = int(settings.orchestration_queue_soft_limit)
    hard = int(settings.orchestration_queue_hard_limit)
    cur.execute("SELECT count(*) AS n FROM orch_jobs WHERE queue_class = %s AND status IN ('queued', 'retrying')",
                [op.queue_class.value])
    depth = int(cur.fetchone()["n"])
    if depth >= hard and priority.priority_class is PriorityClass.BULK:
        raise OrchestrationError(
            "admission_rejected", "The background queue is full. Bulk work will be accepted again shortly.",
            retry_after_s=300.0, data={"queue_depth": depth},
        )
    throttle = 0.0
    lane = "normal"
    if depth >= soft and priority.priority_class in (PriorityClass.BACKGROUND, PriorityClass.BULK):
        # Progressive: the deeper the queue, the later this work becomes visible.
        throttle = min(900.0, 5.0 * (depth - soft + 1) ** 0.5)
        lane = "throttled"
    return AdmissionDecision(wait, throttle, lane)
