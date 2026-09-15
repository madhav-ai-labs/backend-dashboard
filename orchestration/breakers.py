"""§21 — circuit breakers, plus the AI-specific breakers of §20.

The classic breaker, per dependency:

    CLOSED --[failures >= threshold within window]--> OPEN (fail fast, no calls)
    OPEN   --[cooldown elapsed]------------------------> HALF_OPEN (one trial call)
    HALF_OPEN --[trial succeeds]--> CLOSED
    HALF_OPEN --[trial fails]-----> OPEN (cooldown restarts)

Every transition updates the dependency health registry, so admission and model
routing see a failing model before the next request pays a timeout to find out.

And three breakers that watch for runaway AI behaviour rather than failure:

  CostVelocityBreaker     spend per organisation over a window
  RepeatedPromptBreaker   the same prompt from the same user, over and over
  ContextGrowthBreaker    a session whose prompts keep growing (an agent loop)
"""
from __future__ import annotations

import hashlib
import threading
import time
from collections import deque
from typing import Callable

from Backend.orchestration.contracts import OrchestrationError

CLOSED, OPEN, HALF_OPEN = "closed", "open", "half_open"


class CircuitBreaker:
    def __init__(self, name: str, *, failure_threshold: int = 5, window_s: float = 60.0,
                 cooldown_s: float = 30.0, clock: Callable[[], float] = time.monotonic):
        self.name = name
        self.failure_threshold = failure_threshold
        self.window_s = window_s
        self.cooldown_s = cooldown_s
        self._clock = clock
        self._lock = threading.Lock()
        self._failures: deque[float] = deque()
        self._state = CLOSED
        self._opened_at = 0.0
        self._trial_in_flight = False

    @property
    def state(self) -> str:
        with self._lock:
            self._tick()
            return self._state

    def _tick(self) -> None:
        if self._state == OPEN and self._clock() - self._opened_at >= self.cooldown_s:
            self._set(HALF_OPEN)

    def _set(self, state: str, detail: str | None = None) -> None:
        if state == self._state:
            return
        previous, self._state = self._state, state
        if state == OPEN:
            self._opened_at = self._clock()
        if state != HALF_OPEN:
            self._trial_in_flight = False
        _notify(self.name, previous, state, detail)

    def would_allow(self) -> bool:
        """Would a call be let through now? (Read-only — for routing decisions.)"""
        with self._lock:
            self._tick()
            return self._state == CLOSED or (self._state == HALF_OPEN and not self._trial_in_flight)

    def allow(self) -> bool:
        """Take permission for one call. In HALF_OPEN only one trial call at a time."""
        with self._lock:
            self._tick()
            if self._state == CLOSED:
                return True
            if self._state == HALF_OPEN and not self._trial_in_flight:
                self._trial_in_flight = True
                return True
            return False

    def record_success(self) -> None:
        with self._lock:
            self._failures.clear()
            self._set(CLOSED)

    def record_failure(self, detail: str | None = None) -> None:
        with self._lock:
            now = self._clock()
            if self._state == HALF_OPEN:
                self._set(OPEN, detail)
                return
            self._failures.append(now)
            while self._failures and now - self._failures[0] > self.window_s:
                self._failures.popleft()
            if len(self._failures) >= self.failure_threshold:
                self._set(OPEN, detail)

    def force(self, state: str) -> None:
        """Recovery: restore a persisted state after a restart."""
        with self._lock:
            self._set(state)


_breakers: dict[str, CircuitBreaker] = {}
_breakers_lock = threading.Lock()
_listeners: list[Callable[[str, str, str, str | None], None]] = []


def get_breaker(name: str) -> CircuitBreaker:
    with _breakers_lock:
        breaker = _breakers.get(name)
        if breaker is None:
            breaker = _breakers[name] = CircuitBreaker(name)
        return breaker


def all_breakers() -> dict[str, str]:
    with _breakers_lock:
        items = list(_breakers.items())
    return {name: b.state for name, b in items}


def reset_breakers() -> None:
    with _breakers_lock:
        _breakers.clear()


def on_transition(listener: Callable[[str, str, str, str | None], None]) -> None:
    _listeners.append(listener)


def _notify(name: str, previous: str, state: str, detail: str | None) -> None:
    for listener in list(_listeners):
        try:
            listener(name, previous, state, detail)
        except Exception:
            pass


# ---------------------------------------------------------------------------
# §20 — runaway AI protection
# ---------------------------------------------------------------------------

class CostVelocityBreaker:
    """Refuse further paid model calls for an organisation spending too fast."""

    def __init__(self, *, max_cost: float, window_s: float = 600.0, clock: Callable[[], float] = time.monotonic):
        self.max_cost = max_cost
        self.window_s = window_s
        self._clock = clock
        self._spend: dict[int, deque[tuple[float, float]]] = {}
        self._lock = threading.Lock()

    def record(self, organization_id: int, cost: float) -> None:
        if cost <= 0:
            return
        with self._lock:
            self._spend.setdefault(organization_id, deque()).append((self._clock(), cost))

    def check(self, organization_id: int) -> None:
        with self._lock:
            now = self._clock()
            window = self._spend.get(organization_id, deque())
            while window and now - window[0][0] > self.window_s:
                window.popleft()
            spent = sum(c for _, c in window)
        if spent >= self.max_cost:
            raise OrchestrationError(
                "admission_rejected", "AI spend for this organisation is unusually high right now; paid models are paused.",
                retry_after_s=self.window_s / 4, data={"breaker": "cost_velocity", "spent": round(spent, 4)},
            )


class RepeatedPromptBreaker:
    """The same prompt from the same caller many times a minute is a loop, not work."""

    def __init__(self, *, max_repeats: int = 5, window_s: float = 60.0, clock: Callable[[], float] = time.monotonic):
        self.max_repeats = max_repeats
        self.window_s = window_s
        self._clock = clock
        self._seen: dict[tuple[str, str], deque[float]] = {}
        self._lock = threading.Lock()

    def check_and_record(self, caller: str, prompt: str) -> None:
        digest = hashlib.sha256(" ".join(prompt.split()).encode("utf-8")).hexdigest()
        with self._lock:
            now = self._clock()
            window = self._seen.setdefault((caller, digest), deque())
            while window and now - window[0] > self.window_s:
                window.popleft()
            if len(window) >= self.max_repeats:
                raise OrchestrationError(
                    "admission_rejected", "This exact request has been repeated many times in a minute and was paused.",
                    retry_after_s=self.window_s, data={"breaker": "repeated_prompt"},
                )
            window.append(now)


class ContextGrowthBreaker:
    """A session whose prompt grows on every call past a size limit is runaway context."""

    def __init__(self, *, max_chars: int = 120_000, consecutive_growth: int = 6):
        self.max_chars = max_chars
        self.consecutive_growth = consecutive_growth
        self._history: dict[str, list[int]] = {}
        self._lock = threading.Lock()

    def check_and_record(self, session_key: str, prompt_chars: int) -> None:
        with self._lock:
            history = self._history.setdefault(session_key, [])
            history.append(prompt_chars)
            del history[:-(self.consecutive_growth + 1)]
            growing = len(history) > self.consecutive_growth and all(b > a for a, b in zip(history, history[1:]))
        if growing and prompt_chars > self.max_chars:
            raise OrchestrationError(
                "admission_rejected", "This conversation's context has grown too large to continue safely.",
                data={"breaker": "context_growth", "prompt_chars": prompt_chars},
            )


_cost: CostVelocityBreaker | None = None
_repeat = RepeatedPromptBreaker()
_growth = ContextGrowthBreaker()


def cost_velocity() -> CostVelocityBreaker:
    global _cost
    if _cost is None:
        from Backend.config import get_settings

        _cost = CostVelocityBreaker(max_cost=float(get_settings().cost_velocity_max))
    return _cost


def repeated_prompts() -> RepeatedPromptBreaker:
    return _repeat


def context_growth() -> ContextGrowthBreaker:
    return _growth
