"""The queue backend contract (§7).

The outbox relay pushes, worker pools pop. Anything that satisfies this protocol
can hold the queue: Postgres today (`postgres.py`), Redis when production needs
it. The backend is DISPOSABLE by contract — Postgres (`orch_jobs` + the outbox)
is the source of truth, and `recovery.rebuild_queue` can repopulate an empty
backend from it at any time (§36).

`Backend/scratchpad/orchestration_core_check.py` runs the same backend-contract
checks against whichever backend is configured, so a Redis implementation is
proven by the suite that proved this one.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class QueueItem:
    job_id: int
    queue_class: str
    organization_id: int
    gate_priority: int
    gate_rank: int
    org_tag: float
    user_tag: float
    #: A job only a reserved worker for this organisation may take (§34).
    reserved_org: int | None = None
    delay_s: float = 0.0


class QueueBackend(Protocol):
    name: str

    def push(self, item: QueueItem, cur=None) -> None:
        """Make a job available. Idempotent: pushing the same job twice is one item."""

    def pop(self, queue_class: str, *, max_gate_priority: int = 3,
            reserved_for: int | None = None) -> QueueItem | None:
        """Take the most deserving available item, or None. Exactly one popper wins an item."""

    def remove(self, job_id: int) -> None:
        """Forget a job (cancelled while queued)."""

    def contains(self, job_id: int) -> bool: ...

    def depth(self, queue_class: str | None = None) -> int: ...

    def clear(self) -> int:
        """Drop everything — what losing Redis would do. Recovery rebuilds it."""

    def ping(self) -> bool: ...
