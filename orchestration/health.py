"""§22 — the dependency health registry.

Rather than discovering that Ollama is down when a lawyer's request times out
against it, the platform keeps an explicit, current answer for every dependency:

    AVAILABLE · DEGRADED · UNAVAILABLE

fed two ways — active probes on a schedule, and passive signals from the circuit
breakers every real call already reports to. Admission (`admission.py`) and model
routing (`resources.py`) read it BEFORE accepting or routing work, so degradation
is proactive.

State is persisted to `dependency_health` with a history in
`dependency_health_events`, so the operations screen and a restarted process see
the same picture.
"""
from __future__ import annotations

import importlib.util
import logging
import os
import threading
from dataclasses import dataclass
from typing import Callable

import httpx

from Backend.config import get_settings
from Backend.db import execute, fetch_all
from Backend.orchestration import control_plane
from Backend.orchestration.breakers import CLOSED, HALF_OPEN, OPEN, on_transition
from Backend.orchestration.contracts import DependencyState

log = logging.getLogger("madhav.orchestration.health")


@dataclass
class DependencyStatus:
    name: str
    state: DependencyState
    detail: str | None = None
    breaker: str = CLOSED


USER_MESSAGES = {
    "ollama": "The AI model service is not running, so AI analysis is temporarily unavailable.",
    "postgres": "The database is temporarily unavailable.",
    "ocr": "Scanned-document text recognition is not enabled on this deployment.",
    "storage": "File storage is temporarily unavailable.",
    "embeddings": "Semantic search is temporarily unavailable; keyword search still works.",
}


class HealthRegistry:
    def __init__(self, *, persist: bool = True):
        self._lock = threading.Lock()
        self._status: dict[str, DependencyStatus] = {}
        self._persist = persist
        self._probes: dict[str, Callable[[], tuple[DependencyState, str | None]]] = {}

    # -- reads ---------------------------------------------------------------

    def state(self, name: str) -> DependencyState:
        with self._lock:
            status = self._status.get(name)
        return status.state if status else DependencyState.AVAILABLE

    def snapshot(self) -> list[dict]:
        with self._lock:
            items = list(self._status.values())
        return [{"dependency": s.name, "state": s.state.value, "detail": s.detail, "breaker": s.breaker}
                for s in sorted(items, key=lambda s: s.name)]

    def user_message(self, name: str) -> str | None:
        base = name.split(":", 1)[0]
        return USER_MESSAGES.get(name) or USER_MESSAGES.get(base)

    # -- writes --------------------------------------------------------------

    def set(self, name: str, state: DependencyState, detail: str | None = None, *, breaker: str | None = None) -> None:
        with self._lock:
            previous = self._status.get(name)
            changed = previous is None or previous.state != state
            self._status[name] = DependencyStatus(name, state, detail,
                                                  breaker or (previous.breaker if previous else CLOSED))
        if self._persist:
            try:
                execute(
                    """
                    INSERT INTO dependency_health (dependency, state, breaker_state, detail)
                    VALUES (%s, %s, %s, %s)
                    ON CONFLICT (dependency) DO UPDATE SET state = EXCLUDED.state,
                        breaker_state = EXCLUDED.breaker_state, detail = EXCLUDED.detail, checked_at = NOW(),
                        changed_at = CASE WHEN dependency_health.state <> EXCLUDED.state THEN NOW()
                                          ELSE dependency_health.changed_at END
                    """,
                    [name, state.value, self._status[name].breaker, (detail or "")[:500] or None],
                )
                if changed:
                    execute(
                        "INSERT INTO dependency_health_events (dependency, from_state, to_state, detail) VALUES (%s, %s, %s, %s)",
                        [name, previous.state.value if previous else None, state.value, (detail or "")[:500] or None],
                    )
            except Exception:
                pass

    def register_probe(self, name: str, probe: Callable[[], tuple[DependencyState, str | None]]) -> None:
        self._probes[name] = probe

    def probe_all(self) -> list[dict]:
        for name, probe in list(self._probes.items()):
            try:
                state, detail = probe()
            except Exception as exc:
                state, detail = DependencyState.UNAVAILABLE, f"{type(exc).__name__}: {exc}"
            # A breaker that is open outranks a probe that happened to succeed.
            with self._lock:
                current = self._status.get(name)
            if current and current.breaker == OPEN and state is DependencyState.AVAILABLE:
                state, detail = DependencyState.DEGRADED, "circuit open after recent failures"
            self.set(name, state, detail)
        return self.snapshot()

    def restore(self) -> None:
        """Reload persisted states (recovery, §36)."""
        try:
            for row in fetch_all("SELECT dependency, state, breaker_state, detail FROM dependency_health"):
                with self._lock:
                    self._status[row["dependency"]] = DependencyStatus(
                        row["dependency"], DependencyState(row["state"]), row["detail"], row["breaker_state"])
        except Exception:
            pass

    def on_breaker(self, name: str, previous: str, state: str, detail: str | None) -> None:
        mapped = {OPEN: DependencyState.UNAVAILABLE, HALF_OPEN: DependencyState.DEGRADED,
                  CLOSED: DependencyState.AVAILABLE}[state]
        self.set(name, mapped, detail or f"circuit {state}", breaker=state)
        if state == OPEN:
            from Backend.orchestration import audit
            from Backend.orchestration.contracts import AuditEventType

            audit.record(AuditEventType.CIRCUIT_OPENED, organization_id=None, resource_type="dependency",
                         resource_id=name, metadata={"from": previous, "detail": detail})


# ---------------------------------------------------------------------------
# Probes
# ---------------------------------------------------------------------------

def _probe_postgres() -> tuple[DependencyState, str | None]:
    from Backend.db import fetch_one, pool_stats

    fetch_one("SELECT 1 AS ok")
    pool = pool_stats()
    if pool["max"] and pool["in_use"] >= pool["max"]:
        return DependencyState.DEGRADED, f"connection pool saturated ({pool['in_use']}/{pool['max']})"
    return DependencyState.AVAILABLE, None


def _ollama_tags() -> list[str]:
    settings = get_settings()
    response = httpx.get(f"{settings.ollama_url.rstrip('/')}/api/tags", timeout=3.0)
    response.raise_for_status()
    return [m.get("name", "") for m in response.json().get("models", [])]


def _probe_ollama() -> tuple[DependencyState, str | None]:
    if not get_settings().enable_llm:
        return DependencyState.UNAVAILABLE, "ENABLE_LLM is off"
    _ollama_tags()
    return DependencyState.AVAILABLE, None


def _model_probe(model: str) -> Callable[[], tuple[DependencyState, str | None]]:
    def probe() -> tuple[DependencyState, str | None]:
        if not get_settings().enable_llm:
            return DependencyState.UNAVAILABLE, "ENABLE_LLM is off"
        names = _ollama_tags()
        if model in names or f"{model}:latest" in names:
            return DependencyState.AVAILABLE, None
        return DependencyState.UNAVAILABLE, f"{model} is not pulled on this Ollama"
    return probe


def _probe_module(module: str, flag: bool = True, off_detail: str = "disabled") -> Callable[[], tuple[DependencyState, str | None]]:
    def probe() -> tuple[DependencyState, str | None]:
        if not flag:
            return DependencyState.UNAVAILABLE, off_detail
        if importlib.util.find_spec(module) is None:
            return DependencyState.UNAVAILABLE, f"{module} is not installed"
        return DependencyState.AVAILABLE, None
    return probe


def _probe_storage() -> tuple[DependencyState, str | None]:
    path = get_settings().storage_path
    return (DependencyState.AVAILABLE, None) if os.access(path, os.W_OK) else (DependencyState.UNAVAILABLE, "not writable")


def _probe_pgvector() -> tuple[DependencyState, str | None]:
    from Backend.research.retrieval import vector_column_available

    return (DependencyState.AVAILABLE, None) if vector_column_available() else (
        DependencyState.DEGRADED, "no vector column; lexical retrieval only")


def _probe_queue() -> tuple[DependencyState, str | None]:
    from Backend.orchestration.queues import get_queue

    backend = get_queue()
    return (DependencyState.AVAILABLE, backend.name) if backend.ping() else (DependencyState.UNAVAILABLE, backend.name)


def _probe_external() -> tuple[DependencyState, str | None]:
    settings = get_settings()
    if not settings.llm_fallback_provider:
        return DependencyState.UNAVAILABLE, "not configured (and never used without an organisation's authorization)"
    return DependencyState.AVAILABLE, "configured; used only for organisations that authorized it"


_registry: HealthRegistry | None = None
_registry_lock = threading.Lock()


def get_health() -> HealthRegistry:
    global _registry
    if _registry is None:
        with _registry_lock:
            if _registry is None:
                _registry = _build()
    return _registry


def set_health(registry: HealthRegistry | None) -> None:
    global _registry
    _registry = registry


def _build() -> HealthRegistry:
    settings = get_settings()
    registry = HealthRegistry()
    registry.register_probe("postgres", _probe_postgres)
    registry.register_probe("ollama", _probe_ollama)
    for model in control_plane.local_models():
        registry.register_probe(f"model:{model}", _model_probe(model))
    registry.register_probe("embeddings", _probe_module("sentence_transformers", settings.enable_embeddings))
    registry.register_probe("pgvector", _probe_pgvector)
    registry.register_probe("storage", _probe_storage)
    registry.register_probe("ocr", _probe_module("pytesseract", settings.enable_ocr, "ENABLE_OCR is off"))
    registry.register_probe("weasyprint", _probe_module("weasyprint"))
    registry.register_probe("queue_backend", _probe_queue)
    registry.register_probe("external_llm", _probe_external)
    on_transition(registry.on_breaker)
    return registry
