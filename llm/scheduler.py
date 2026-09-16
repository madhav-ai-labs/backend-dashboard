"""The model scheduler: one priority-ordered gate in front of every generation.

Why it exists. Local Ollama runs one generation at a time. Without a gate, a
background healing check and a lawyer's research request simply both call it,
and whichever arrived second waits behind the first — so a job nobody is waiting
on can add a minute to a request somebody is. Healing is only acceptable if it
consumes capacity the lawyer is not using.

The rule it enforces:

    P0  user research / drafting generation     — the request someone is waiting on
    P1  user-triggered background work           — Refresh All, Re-verify, drafting review
    P2  on-demand healing                        — enqueued after a case is researched
    P3  bulk corpus repair                       — the ingestion-review backlog

A free slot always goes to the best-priority waiter, oldest first. What the
gate cannot do is interrupt a generation already running — Ollama has no
pre-emption — so background work cooperates instead: it streams, and between
tokens asks `should_yield()`. If a better-priority request is waiting it stops,
releases the slot, and goes back to its queue without that counting as a
failure. A lawyer waits behind background work only until its next token
(or, before the first one, until the model has read the prompt).

Every model call already funnels through `llm/adapter.py`'s `_generate_text` and
`_stream_text`, so that is the only place the gate is taken — no call site
schedules itself, and none can forget to.

In-process on purpose. The healing worker is a thread in the API process so it
shares this gate. `acquire(priority)` is the seam: moving model execution to
another process or raising concurrency later means a different implementation
behind the same four methods, not a redesign of the callers.

Within a priority level (orchestration v3, §10 and §14) two more keys order the
waiters, so this stays the ONE model scheduler rather than gaining a competitor:

    priority  →  rank (URGENT before NORMAL inside P0)  →  organisation fair tag
              →  user fair tag  →  arrival

The fair tags come from `orchestration/fairness.py` — the same start-time fair
queueing state the job queues use — so one organisation, user or case firing
many requests cannot monopolise the model while others wait at the same level.
With a single tenant, or no tags at all, the order is exactly the old arrival
order. `should_yield` still looks at priority only: a rank or a fair tag never
pre-empts a running generation.
"""
from __future__ import annotations

import heapq
import itertools
import logging
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Callable, Iterator

log = logging.getLogger("madhav.llm.scheduler")

P0, P1, P2, P3 = 0, 1, 2, 3
PRIORITY_NAMES = {P0: "user", P1: "user_background", P2: "healing", P3: "bulk"}

#: Priorities that count as a person using the model. Background work backs off
#: for a short while after any of these, so it cannot slip into the gap between a
#: lawyer's generate and their next refine.
USER_PRIORITIES = frozenset({P0, P1})


class ModelBusy(TimeoutError):
    """A caller asked to wait a bounded time for a slot and did not get one."""


@dataclass(order=True)
class _Ticket:
    priority: int
    rank: int
    org_tag: float
    user_tag: float
    seq: int
    label: str = field(compare=False, default="")
    since: float = field(compare=False, default=0.0)
    organization_id: int | None = field(compare=False, default=None)
    #: Who is waiting — a job uid — so a queued request can be promoted in place.
    owner: str | None = field(compare=False, default=None)


class ModelGate:
    """Capacity-limited, priority-ordered access to the model."""

    def __init__(self, capacity: int = 1, *, clock: Callable[[], float] = time.monotonic):
        if capacity < 1:
            raise ValueError("capacity must be at least 1")
        self._capacity = capacity
        self._clock = clock
        self._cond = threading.Condition()
        self._seq = itertools.count()
        self._waiting: list[_Ticket] = []
        self._active: dict[int, _Ticket] = {}
        # -inf, not 0: a clock that starts near zero would otherwise read as
        # "a user was just here" for the first cooldown after startup.
        self._last_user_activity = float("-inf")
        self._granted = {p: 0 for p in PRIORITY_NAMES}
        # The largest fair tag granted so far. An untagged waiter (a script, a
        # check) queues at it, i.e. in arrival order among tagged work.
        self._vtime = 0.0

    # -- acquisition -------------------------------------------------------

    @contextmanager
    def acquire(
        self, priority: int = P0, *, timeout: float | None = None, label: str = "",
        rank: int = 0, fair_tags: tuple[float, float] | None = None, organization_id: int | None = None,
        owner: str | None = None,
    ) -> Iterator[_Ticket]:
        """Hold one generation slot for the duration of the block."""
        if priority not in PRIORITY_NAMES:
            raise ValueError(f"unknown priority {priority!r}")
        deadline = None if timeout is None else self._clock() + timeout

        with self._cond:
            org_tag, user_tag = fair_tags if fair_tags is not None else (self._vtime, self._vtime)
            ticket = _Ticket(priority, int(rank), float(org_tag), float(user_tag), next(self._seq), label,
                             self._clock(), organization_id, owner)
            heapq.heappush(self._waiting, ticket)
            if priority in USER_PRIORITIES:
                self._last_user_activity = self._clock()
            try:
                while not self._may_start(ticket):
                    remaining = None if deadline is None else deadline - self._clock()
                    if remaining is not None and remaining <= 0:
                        raise ModelBusy(f"no model slot within {timeout}s")
                    self._cond.wait(remaining)
            except BaseException:
                self._discard(ticket)
                self._cond.notify_all()
                raise
            self._discard(ticket)
            self._active[ticket.seq] = ticket
            self._granted[priority] += 1
            self._vtime = max(self._vtime, ticket.org_tag)

        try:
            yield ticket
        finally:
            with self._cond:
                self._active.pop(ticket.seq, None)
                if priority in USER_PRIORITIES:
                    self._last_user_activity = self._clock()
                self._cond.notify_all()

    def promote(self, owner: str, priority: int, rank: int = 0) -> bool:
        """Move a waiting ticket up to `priority`/`rank` — never down.

        A lawyer clicking a preset that is already queued as background work
        promotes that work rather than starting a second generation. Returns
        True when a waiting ticket was re-ranked. A ticket already holding a slot
        is not a waiter; its job's yield checks read the new priority instead.
        """
        if priority not in PRIORITY_NAMES:
            raise ValueError(f"unknown priority {priority!r}")
        with self._cond:
            changed = False
            for t in self._waiting:
                if t.owner == owner and (priority, rank) < (t.priority, t.rank):
                    t.priority, t.rank = priority, int(rank)
                    changed = True
            if changed:
                heapq.heapify(self._waiting)
                if priority in USER_PRIORITIES:
                    self._last_user_activity = self._clock()
                self._cond.notify_all()
            return changed

    def _may_start(self, ticket: _Ticket) -> bool:
        return len(self._active) < self._capacity and bool(self._waiting) and self._waiting[0] is ticket

    def _discard(self, ticket: _Ticket) -> None:
        try:
            self._waiting.remove(ticket)
        except ValueError:
            return
        heapq.heapify(self._waiting)

    # -- cooperation -------------------------------------------------------

    def should_yield(self, priority: int) -> bool:
        """Is someone more important waiting for a slot right now?

        Background work calls this between tokens. Strictly better priority only:
        two bulk jobs never pre-empt each other, which would just thrash.
        """
        with self._cond:
            return any(t.priority < priority for t in self._waiting)

    def idle_for(self, seconds: float) -> bool:
        """True when nothing is running or waiting and no user work for `seconds`."""
        with self._cond:
            if self._active or self._waiting:
                return False
            return self._clock() - self._last_user_activity >= seconds

    def wait_for_change(self, timeout: float) -> None:
        """Sleep until the gate's state changes, or `timeout` passes."""
        with self._cond:
            self._cond.wait(timeout)

    def wake(self) -> None:
        """Wake anything sleeping in `wait_for_change` — e.g. a worker being stopped."""
        with self._cond:
            self._cond.notify_all()

    # -- observation -------------------------------------------------------

    def stats(self) -> dict:
        with self._cond:
            now = self._clock()
            return {
                "capacity": self._capacity,
                "active": [
                    {"priority": PRIORITY_NAMES[t.priority], "label": t.label,
                     "running_for_s": round(now - t.since, 1)}
                    for t in self._active.values()
                ],
                "waiting": {
                    PRIORITY_NAMES[p]: sum(1 for t in self._waiting if t.priority == p)
                    for p in PRIORITY_NAMES
                },
                "waiting_by_organization": _count_by_org(self._waiting),
                "granted": {PRIORITY_NAMES[p]: n for p, n in self._granted.items()},
                "seconds_since_user_activity": (
                    None if self._last_user_activity == float("-inf")
                    else round(now - self._last_user_activity, 1)
                ),
            }


def _count_by_org(tickets: list[_Ticket]) -> dict[str, int]:
    out: dict[str, int] = {}
    for t in tickets:
        key = str(t.organization_id) if t.organization_id is not None else "untagged"
        out[key] = out.get(key, 0) + 1
    return out


_gate: ModelGate | None = None
_gate_lock = threading.Lock()


def get_gate() -> ModelGate:
    """The process-wide gate, sized from MODEL_CONCURRENCY on first use."""
    global _gate
    if _gate is None:
        with _gate_lock:
            if _gate is None:
                from Backend.config import get_settings

                capacity = max(1, int(getattr(get_settings(), "model_concurrency", 1) or 1))
                _gate = ModelGate(capacity)
                log.info("Model scheduler ready (capacity %d)", capacity)
    return _gate


def set_gate(gate: ModelGate | None) -> None:
    """Replace the process-wide gate. For the check suites."""
    global _gate
    with _gate_lock:
        _gate = gate
