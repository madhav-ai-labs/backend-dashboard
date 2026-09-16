"""Model scheduler checks — user work always wins the model.

Local Ollama runs one generation at a time, and self-healing is only acceptable
if it consumes capacity the lawyer is not using. These are the properties that
make that true:

  * capacity 1 never runs two generations at once, whoever asks;
  * a waiting user request is served before a waiting background one, however
    long the background one has been waiting;
  * a stream holds its slot until it is closed — and an abandoned stream frees it;
  * background work yields between tokens the moment user work is waiting;
  * background work does not start in the gap right after user work.

No model is called: `_stream_ollama` / `_call_ollama_blocking` are replaced with
paced fakes, so what is measured is the gate, not Ollama.

    python Backend/scratchpad/scheduler_check.py
"""
from __future__ import annotations

import sys
import threading
import time
from pathlib import Path

_BACKEND_DIR = Path(__file__).resolve().parents[1]
_PROJECT_ROOT = _BACKEND_DIR.parent
for candidate in (_PROJECT_ROOT, _BACKEND_DIR):
    if str(candidate) not in sys.path:
        sys.path.insert(0, str(candidate))

from Backend.llm import adapter  # noqa: E402
from Backend.llm.scheduler import P0, P1, P2, P3, ModelBusy, ModelGate, set_gate  # noqa: E402

PASS = 0
FAIL = 0


def check(name: str, ok: bool, detail: str = "") -> None:
    global PASS, FAIL
    print(f"  {'PASS' if ok else 'FAIL'}  {name}" + (f" -- {detail}" if detail else ""))
    if ok:
        PASS += 1
    else:
        FAIL += 1


# --- a fake model that records concurrency ---------------------------------

class FakeModel:
    def __init__(self, tokens: int = 20, delay: float = 0.02):
        self.tokens = tokens
        self.delay = delay
        self.running = 0
        self.peak = 0
        self.order: list[str] = []
        self.entered_at: dict[str, float] = {}
        self._lock = threading.Lock()

    def _enter(self, label: str) -> None:
        with self._lock:
            self.running += 1
            self.peak = max(self.peak, self.running)
            self.order.append(label)
            self.entered_at[label] = time.perf_counter()

    def _leave(self) -> None:
        with self._lock:
            self.running -= 1

    def stream(self, settings, system_prompt, user_prompt, *, preset, max_tokens):  # noqa: ANN001
        self._enter(user_prompt)
        try:
            for i in range(self.tokens):
                time.sleep(self.delay)
                yield f"t{i} "
        finally:
            self._leave()

    def blocking(self, settings, system_prompt, user_prompt, *, preset, max_tokens):  # noqa: ANN001
        self._enter(user_prompt)
        try:
            time.sleep(self.tokens * self.delay)
            return f"done:{user_prompt}"
        finally:
            self._leave()


def install(model: FakeModel, capacity: int = 1) -> ModelGate:
    gate = ModelGate(capacity)
    set_gate(gate)
    adapter._stream_ollama = model.stream
    adapter._call_ollama_blocking = model.blocking
    return gate


def wait_until(predicate, timeout: float = 5.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if predicate():
            return True
        time.sleep(0.005)
    return False


print("\n[1] Capacity 1 never runs two generations")
model = FakeModel(tokens=6, delay=0.02)
gate = install(model)
threads = [
    threading.Thread(target=lambda i=i: adapter.generate_llm_completion(f"job{i}", style="research_preset",
                                                                        priority=(P0, P2, P3)[i % 3]))
    for i in range(9)
]
for t in threads:
    t.start()
for t in threads:
    t.join()
check("nine concurrent callers, peak concurrency 1", model.peak == 1, f"peak {model.peak}")
check("every one of them was served", len(model.order) == 9, f"{len(model.order)} served")

print("\n[2] A waiting user request is served before a waiting background one")
model = FakeModel(tokens=10, delay=0.02)
gate = install(model)
holder = threading.Thread(target=lambda: adapter.generate_llm_completion("holder", style="brief", priority=P0))
holder.start()
wait_until(lambda: model.running == 1)
# Background queues FIRST, then the user request arrives.
bg = threading.Thread(target=lambda: adapter.generate_llm_completion("bulk", style="brief", priority=P3))
bg.start()
wait_until(lambda: gate.stats()["waiting"]["bulk"] == 1)
time.sleep(0.03)
user = threading.Thread(target=lambda: adapter.generate_llm_completion("user", style="brief", priority=P0))
user.start()
for t in (holder, bg, user):
    t.join()
check("the user request overtook the background one that queued earlier",
      model.order == ["holder", "user", "bulk"], str(model.order))

print("\n[3] Among equals, first come first served")
model = FakeModel(tokens=5, delay=0.02)
gate = install(model)
holder = threading.Thread(target=lambda: adapter.generate_llm_completion("holder", style="brief"))
holder.start()
wait_until(lambda: model.running == 1)
arrivals = []
for name in ("a", "b", "c"):
    t = threading.Thread(target=lambda n=name: adapter.generate_llm_completion(n, style="brief", priority=P2))
    t.start()
    arrivals.append(t)
    wait_until(lambda n=len(arrivals): gate.stats()["waiting"]["healing"] == n)
for t in [holder, *arrivals]:
    t.join()
check("same-priority waiters run in arrival order", model.order == ["holder", "a", "b", "c"], str(model.order))

print("\n[4] A stream holds its slot until it is closed")
model = FakeModel(tokens=50, delay=0.01)
gate = install(model)
stream = adapter.stream_llm_completion("streaming", style="brief")
check("creating a stream takes no slot — nothing runs until it is read",
      not gate.stats()["active"], str(gate.stats()["active"]))
next(stream)
check("reading it takes the slot", len(gate.stats()["active"]) == 1)
blocked = threading.Event()
other = threading.Thread(target=lambda: (adapter.generate_llm_completion("other", style="brief"), blocked.set()))
other.start()
time.sleep(0.15)
check("a second caller waits while the stream is open", not blocked.is_set())
stream.close()
check("closing the stream frees the slot for it", wait_until(blocked.is_set, 3.0))
other.join()

print("\n[5] An abandoned stream cannot pin the model")
model = FakeModel(tokens=50, delay=0.01)
gate = install(model)


def abandon() -> None:
    s = adapter.stream_llm_completion("abandoned", style="brief")
    next(s)
    # dropped without close(): garbage collection must run its finally


abandon()
import gc  # noqa: E402

gc.collect()
check("the slot came back after the stream was dropped",
      wait_until(lambda: not gate.stats()["active"], 3.0), str(gate.stats()["active"]))

print("\n[6] Background work yields between tokens when user work waits")
model = FakeModel(tokens=200, delay=0.01)
gate = install(model)
outcome: dict[str, object] = {}


def background() -> None:
    try:
        outcome["text"] = adapter.generate_background_completion("heal", style="brief", priority=P2)
    except adapter.ModelYielded as exc:
        outcome["yielded"] = str(exc)


bg = threading.Thread(target=background)
bg.start()
wait_until(lambda: model.running == 1)
time.sleep(0.1)
started = time.perf_counter()
adapter.generate_llm_completion("lawyer", style="research_preset", priority=P0)
# Measured to the moment the model actually began the lawyer's request, not
# inferred by subtracting run time — that arithmetic hides a real wait.
waited = model.entered_at["lawyer"] - started
bg.join()
check("the background generation stopped", "yielded" in outcome, str(outcome)[:90])
check("and returned no partial text", "text" not in outcome)
check("the user request was not made to wait for the whole background generation",
      waited < 0.25, f"reached the model {waited:.3f}s after asking (the background run alone was ~2s)")
check("peak concurrency stayed 1 throughout", model.peak == 1, f"peak {model.peak}")

print("\n[7] Equals do not pre-empt each other")
gate = ModelGate(1)
with gate.acquire(P3):
    t = threading.Thread(target=lambda: gate.acquire(P3).__enter__())
    t.daemon = True
    t.start()
    wait_until(lambda: gate.stats()["waiting"]["bulk"] == 1)
    check("a waiting bulk job does not make a running bulk job yield", not gate.should_yield(P3))
    check("but a waiting bulk job does not outrank a running healing job", not gate.should_yield(P2))

gate = ModelGate(1)
with gate.acquire(P2):
    t = threading.Thread(target=lambda: gate.acquire(P1).__enter__())
    t.daemon = True
    t.start()
    wait_until(lambda: gate.stats()["waiting"]["user_background"] == 1)
    check("a waiting P1 makes a running P2 yield", gate.should_yield(P2))

print("\n[8] Background waits out the cooldown after user work")
clock = [100.0]
gate = ModelGate(1, clock=lambda: clock[0])
check("a fresh gate is idle", gate.idle_for(5))
with gate.acquire(P0):
    check("not idle while user work runs", not gate.idle_for(5))
clock[0] += 2
check("not idle 2s after user work, with a 5s cooldown", not gate.idle_for(5))
clock[0] += 4
check("idle once the cooldown has passed", gate.idle_for(5))
with gate.acquire(P3):
    pass
check("background work does not reset the cooldown", gate.idle_for(5))

print("\n[9] Bounded waits, bad input, and capacity above 1")
gate = ModelGate(1)
with gate.acquire(P0):
    try:
        with gate.acquire(P3, timeout=0.05):
            check("a bounded wait times out", False)
    except ModelBusy:
        check("a bounded wait times out", True)
check("a timed-out waiter leaves no ghost in the queue", sum(gate.stats()["waiting"].values()) == 0)
try:
    with gate.acquire(9):
        pass
    check("an unknown priority is refused", False)
except ValueError:
    check("an unknown priority is refused", True)

model = FakeModel(tokens=6, delay=0.03)
gate = install(model, capacity=2)
threads = [threading.Thread(target=lambda i=i: adapter.generate_llm_completion(f"c{i}", style="brief"))
           for i in range(6)]
for t in threads:
    t.start()
for t in threads:
    t.join()
check("capacity 2 does run two at once — the seam for more concurrency later",
      model.peak == 2, f"peak {model.peak}")

print("\n[10] Promotion: a waiting request moves up in place")
gate = ModelGate(1)
order: list[str] = []


def waiter(name: str, priority: int) -> None:
    with gate.acquire(priority, owner=name):
        order.append(name)


with gate.acquire(P0, label="running"):
    background = threading.Thread(target=waiter, args=("background-job", P2), daemon=True)
    other = threading.Thread(target=waiter, args=("other-user", P1), daemon=True)
    background.start()
    wait_until(lambda: gate.stats()["waiting"]["healing"] == 1)
    other.start()
    wait_until(lambda: gate.stats()["waiting"]["user_background"] == 1)
    check("promote re-ranks the waiting ticket", gate.promote("background-job", P0))
    check("it now counts as user work", gate.stats()["waiting"]["user"] == 1 and gate.stats()["waiting"]["healing"] == 0)
    check("promote never demotes", not gate.promote("background-job", P3))
    check("an unknown owner changes nothing", not gate.promote("nobody", P0))
background.join(2)
other.join(2)
check("the promoted request is served before the P1 waiting beside it", order == ["background-job", "other-user"], order)

print("\n[11] A background generation promoted mid-stream stops yielding")
level = [P2]
model = FakeModel(tokens=40, delay=0.02)
gate = install(model)
result: dict = {}


def background_run() -> None:
    try:
        result["text"] = adapter.generate_background_completion("bg", style="brief", priority=lambda: level[0])
    except adapter.ModelYielded as exc:
        result["yielded"] = str(exc)


bg = threading.Thread(target=background_run, daemon=True)
bg.start()
wait_until(lambda: bool(gate.stats()["active"]))
level[0] = P0  # the lawyer clicked it
blocker = threading.Thread(target=lambda: gate.acquire(P1).__enter__(), daemon=True)
blocker.start()
wait_until(lambda: gate.stats()["waiting"]["user_background"] == 1)
bg.join(5)
check("promoted to P0, it no longer yields to a waiting P1", "text" in result and "yielded" not in result, list(result))

set_gate(None)
print("\n" + ("ALL PASS" if FAIL == 0 else f"{FAIL} FAILED") + f" ({PASS} passed)")
sys.exit(0 if FAIL == 0 else 1)
