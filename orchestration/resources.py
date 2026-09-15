"""§11 — the Resource Manager: jobs are not interchangeable units of work.

A 500-page extraction and a 2-page one are not the same load, and three AI jobs
can exceed a GPU that three job "slots" would happily accept. So every job
declares a `ResourceProfile`, and this module:

* checks **feasibility at admission** — work that needs a resource this
  deployment does not have (OCR switched off, more VRAM than the GPU) is refused
  honestly instead of queued forever;
* **acquires and releases** the contended resources at execution — heavy
  database slots, the embedding slot, the OCR slot, external API quota;
* **routes model calls** (with the health registry and breakers) across the
  configured local models, and — only where an organisation has explicitly
  authorized it — an external provider.

Model slots themselves are the model gate's (`llm/scheduler.py`): it is the one
place model capacity is enforced, so this module reports it rather than
duplicating it.

Capacities are configuration, not telemetry: a counter per resource type is the
Phase-1 form §11 prescribes, and a bin-packing scheduler becomes worth it only
when shared-GPU contention shows up in metrics.
"""
from __future__ import annotations

import threading
import time
from contextlib import contextmanager
from typing import Iterator

from Backend.config import get_settings
from Backend.orchestration import control_plane
from Backend.orchestration.contracts import (
    DegradationLevel,
    DependencyState,
    OrchestrationError,
    QueueClass,
    ResourceProfile,
    TenantContext,
)


class _Slots:
    def __init__(self, name: str, capacity: int):
        self.name = name
        self.capacity = capacity
        self.in_use = 0
        self._cond = threading.Condition()

    def acquire(self, n: int, timeout_s: float) -> bool:
        if n <= 0:
            return True
        deadline = time.monotonic() + timeout_s
        with self._cond:
            while self.in_use + n > self.capacity:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._cond.wait(remaining)
            self.in_use += n
            return True

    def release(self, n: int) -> None:
        if n <= 0:
            return
        with self._cond:
            self.in_use = max(0, self.in_use - n)
            self._cond.notify_all()


class ResourceManager:
    def __init__(self) -> None:
        settings = get_settings()
        self.vram_gb = float(settings.gpu_vram_gb)
        self.slots = {
            "heavy_db": _Slots("heavy_db", int(settings.heavy_db_slots)),
            "embedding": _Slots("embedding", 1 if settings.enable_embeddings else 0),
            "ocr": _Slots("ocr", 1 if settings.enable_ocr else 0),
        }
        self.pools = {
            QueueClass.FAST: int(settings.fast_workers),
            QueueClass.AI: int(settings.ai_workers),
            QueueClass.HEAVY: int(settings.heavy_workers),
        }

    # -- capacity ----------------------------------------------------------

    def pool_capacity(self, queue_class: QueueClass) -> float:
        if queue_class is QueueClass.AI:
            from Backend.llm.scheduler import get_gate

            # AI work is bounded by the model, not by how many threads wait on it.
            return float(get_gate().stats()["capacity"])
        return float(self.pools[queue_class])

    def feasible(self, profile: ResourceProfile) -> None:
        """Refuse work this deployment can never run (§11: "can it be allocated?")."""
        demands = {"heavy_db": profile.heavy_db_slots, "embedding": profile.embedding_slots, "ocr": profile.ocr_slots}
        for name, n in demands.items():
            if n > self.slots[name].capacity:
                label = {"ocr": "OCR is not enabled on this deployment",
                         "embedding": "embeddings are not enabled on this deployment",
                         "heavy_db": "not enough heavy database capacity is configured"}[name]
                raise OrchestrationError("dependency_unavailable", f"This needs {name}, but {label}.",
                                         data={"resource": name})
        if profile.vram_gb > self.vram_gb:
            raise OrchestrationError(
                "dependency_unavailable",
                f"This needs {profile.vram_gb:g} GB of GPU memory; {self.vram_gb:g} GB is available.",
                data={"resource": "vram"},
            )

    @contextmanager
    def acquire(self, profile: ResourceProfile, *, timeout_s: float) -> Iterator[None]:
        taken: list[tuple[_Slots, int]] = []
        try:
            for name, n in (("heavy_db", profile.heavy_db_slots), ("embedding", profile.embedding_slots),
                            ("ocr", profile.ocr_slots)):
                if n <= 0:
                    continue
                slot = self.slots[name]
                if not slot.acquire(n, timeout_s):
                    raise OrchestrationError(
                        "admission_rejected", f"All {name.replace('_', ' ')} capacity is busy. Please try again shortly.",
                        retry_after_s=10.0, data={"resource": name},
                    )
                taken.append((slot, n))
            yield
        finally:
            for slot, n in reversed(taken):
                slot.release(n)

    def stats(self) -> dict:
        return {
            "vram_gb": self.vram_gb,
            "slots": {n: {"capacity": s.capacity, "in_use": s.in_use} for n, s in self.slots.items()},
            "pools": {k.value: v for k, v in self.pools.items()},
            "models": [{"model": m, "vram_gb": control_plane.model_vram_gb(m)} for m in control_plane.local_models()],
        }

    # -- model routing -----------------------------------------------------

    def model_targets(self, tenant: TenantContext, profile: ResourceProfile):
        """The ordered model ladder for one call: L1 primary, L2 other local, then governed external."""
        from Backend.llm import governance
        from Backend.orchestration.breakers import get_breaker
        from Backend.orchestration.health import get_health
        from Backend.orchestration.runtime import ModelTarget

        health = get_health()
        targets: list[ModelTarget] = []
        for index, model in enumerate(control_plane.local_models()):
            if control_plane.model_vram_gb(model) > self.vram_gb:
                continue  # it could never load here
            dep = f"model:{model}"
            if health.state(dep) is DependencyState.UNAVAILABLE or health.state("ollama") is DependencyState.UNAVAILABLE:
                continue
            if not get_breaker(dep).would_allow():
                continue
            level = DegradationLevel.FULL if index == 0 else DegradationLevel.FALLBACK_MODEL
            targets.append(ModelTarget("ollama", model, dep, level))
        external = governance.external_target(tenant)
        if external is not None and get_breaker(external.dependency).would_allow():
            targets.append(external)
        return targets


_manager: ResourceManager | None = None
_lock = threading.Lock()


def get_resources() -> ResourceManager:
    global _manager
    if _manager is None:
        with _lock:
            if _manager is None:
                _manager = ResourceManager()
    return _manager


def set_resources(manager: ResourceManager | None) -> None:
    global _manager
    _manager = manager
