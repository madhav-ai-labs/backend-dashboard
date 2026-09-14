"""The healing worker: drains `model_jobs` on model capacity nobody is using.

A thread in the API process, so it shares the process-wide model scheduler with
every research and drafting request. It only ever asks for a job when the
scheduler reports the model idle and no user generation has run for the
cooldown, and every model call it makes is background priority that yields
between tokens. The effect: healing uses the gaps.

Three kinds of "this did not finish", kept deliberately apart because they call
for different things:

* **Yielded** — a user wanted the model. The job goes straight back to the queue
  with its attempt refunded. The scheduler working as designed.
* **Model unavailable** — Ollama is down or not configured. Deferred without
  spending an attempt, and the worker pauses. Otherwise an outage would march
  the whole 40,000-case backlog to `permanently_failed` in minutes.
* **Failed** — the job itself went wrong. Retried with backoff, then marked
  permanently failed with the error kept for diagnosis.
"""
from __future__ import annotations

import logging
import os
import socket
import threading
import time
from typing import Any, Callable

import httpx

from Backend.config import get_settings
from Backend.healing import corrections, detector, queue
from Backend.llm.adapter import ModelYielded, generate_background_completion
from Backend.llm.scheduler import ModelGate, get_gate
from Backend.research import archive, source_version

log = logging.getLogger("madhav.healing.worker")

#: How long to leave the model alone after finding it unreachable.
MODEL_DOWN_PAUSE_SECONDS = 120
#: How far to push a job whose check needs a model that is not configured.
MODEL_DISABLED_DEFER_SECONDS = 1800


class ModelUnavailable(RuntimeError):
    """The check needs the model and there is no model to ask."""


def _is_connection_failure(exc: BaseException) -> bool:
    if isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout, ConnectionError, socket.gaierror)):
        return True
    text = str(exc).lower()
    return "connection refused" in text or "failed to establish" in text or "all connection attempts failed" in text


def _current_values(case_uid: str) -> dict[str, Any]:
    """What readers see now — corrections included — for the healable fields."""
    from Backend.services.resolved_case_service import get_case_by_uid

    resolved = get_case_by_uid(case_uid) or {}
    return {f: resolved.get(f) for f in source_version.HEALABLE_FIELDS}


def run_heal_job(
    job: dict[str, Any],
    *,
    generate: Callable[..., str] = generate_background_completion,
    settings: Any = None,
    eligible_fields: Any = None,
) -> tuple[str, dict[str, Any]]:
    """Check one case. Returns (completed | skipped, result)."""
    settings = settings or get_settings()
    case_uid = job["case_uid"]
    source = source_version.current_source_version(case_uid)
    if source is None:
        return "skipped", {"outcome": "case_missing"}

    if queue.heal_dedupe_key(case_uid, source) != job["dedupe_key"]:
        # The case changed after this was queued. The version this job names no
        # longer exists, so checking it would be checking the wrong thing: queue
        # the current version instead, at the same priority.
        queue.enqueue_heal(case_uid, source, priority=int(job["priority"]), reason="source_changed")
        return "skipped", {"outcome": "superseded_by_new_version", "source_version_no": source["version_no"]}

    try:
        found = detector.detect(
            case_uid,
            _current_values(case_uid),
            priority=int(job["priority"]),
            generate=generate,
            llm_enabled=bool(settings.enable_llm),
        )
    except ModelYielded:
        raise
    except Exception as exc:
        if _is_connection_failure(exc):
            raise ModelUnavailable(f"model unreachable: {exc}") from exc
        raise

    if found.outcome == "model_unavailable":
        raise ModelUnavailable("the check needs the model and ENABLE_LLM is off")

    created = []
    for proposal in found.proposals:
        row = corrections.propose(
            proposal,
            case_id=source["case_id"],
            case_uid=case_uid,
            source=source,
            model_version=archive.model_version(),
            job_uid=str(job["job_uid"]),
            settings=settings,
            eligible_fields=eligible_fields,
        )
        if row:
            created.append({"correction_uid": str(row["correction_uid"]), "field": row["field_name"],
                            "status": row["status"]})

    result = {**found.summary(), "corrections": created, "source_version_no": source["version_no"]}
    return ("skipped" if found.outcome == "already_valid" else "completed"), result


class HealingWorker:
    """One background loop. Start it once; stop it on shutdown."""

    def __init__(
        self,
        *,
        gate: ModelGate | None = None,
        settings: Any = None,
        worker_id: str | None = None,
        runner: Callable[[dict[str, Any]], tuple[str, dict[str, Any]]] = run_heal_job,
        poll_seconds: float | None = None,
        cooldown_seconds: float | None = None,
    ):
        self.settings = settings or get_settings()
        self.gate = gate
        self.worker_id = worker_id or f"{socket.gethostname()}:{os.getpid()}:healing"
        self.runner = runner
        self.poll = float(poll_seconds if poll_seconds is not None else self.settings.healing_poll_seconds)
        self.cooldown = float(
            cooldown_seconds if cooldown_seconds is not None else self.settings.model_idle_cooldown_seconds
        )
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.current: dict[str, Any] | None = None
        self.paused_until = 0.0
        self.counts = {"completed": 0, "skipped": 0, "yielded": 0, "deferred": 0, "failed": 0}
        self.last_error: str | None = None

    # -- lifecycle ---------------------------------------------------------

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="healing-worker", daemon=True)
        self._thread.start()
        log.info("Healing worker %s started", self.worker_id)

    def stop(self, timeout: float = 10.0) -> None:
        """Stop taking jobs; give a running one back to the queue if it will not finish."""
        self._stop.set()
        (self.gate or get_gate()).wake()  # a worker sleeping on the gate should notice now
        if self._thread:
            self._thread.join(timeout)
        job = self.current
        if job:
            # Still mid-job after the timeout (a model call cannot be interrupted).
            # Release it so the next start picks it up; its result, if it ever
            # arrives, is discarded because the job is no longer ours.
            self.current = None
            queue.release(job, yielded=False)
            log.info("Released job %s on shutdown", job.get("job_uid"))
        log.info("Healing worker %s stopped", self.worker_id)

    @property
    def running(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

    def status(self) -> dict[str, Any]:
        now = time.monotonic()
        return {
            "worker_id": self.worker_id,
            "running": self.running,
            "stopping": self._stop.is_set(),
            "current_job": str(self.current["job_uid"]) if self.current else None,
            "paused_for_s": round(self.paused_until - now, 1) if self.paused_until > now else 0,
            "counts": dict(self.counts),
            "last_error": self.last_error,
        }

    # -- loop --------------------------------------------------------------

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.tick()
            except Exception as exc:  # the loop must outlive any single bad tick
                self.last_error = f"{type(exc).__name__}: {exc}"
                log.exception("Healing worker tick failed")
                self._stop.wait(self.poll)

    def tick(self) -> str:
        """One step. Returns what happened — the check suite drives it directly."""
        if time.monotonic() < self.paused_until:
            self._stop.wait(min(self.poll, self.paused_until - time.monotonic()))
            return "paused"
        gate = self.gate or get_gate()
        if not gate.idle_for(self.cooldown):
            gate.wait_for_change(self.poll)
            return "model_busy"
        job = queue.claim(self.worker_id)
        if not job:
            self._stop.wait(self.poll)
            return "idle"

        self.current = job
        try:
            status, result = self.runner(job)
            if self.current is not job:  # released on shutdown while we worked
                return "discarded"
            queue.complete(job, status=status, result=result)
            self.counts[status] += 1
            return status
        except ModelYielded:
            if self.current is not job:
                return "discarded"
            queue.release(job, yielded=True)
            self.counts["yielded"] += 1
            return "yielded"
        except ModelUnavailable as exc:
            if self.current is not job:
                return "discarded"
            disabled = "ENABLE_LLM" in str(exc)
            queue.defer(job, seconds=MODEL_DISABLED_DEFER_SECONDS if disabled else MODEL_DOWN_PAUSE_SECONDS,
                        reason=str(exc))
            self.paused_until = time.monotonic() + MODEL_DOWN_PAUSE_SECONDS
            self.counts["deferred"] += 1
            self.last_error = str(exc)
            return "deferred"
        except Exception as exc:
            self.last_error = f"{type(exc).__name__}: {exc}"
            if self.current is not job:
                return "discarded"
            ended = queue.fail(job, self.last_error)
            self.counts["failed"] += 1
            log.warning("Healing job %s failed (%s): %s", job.get("job_uid"), ended, exc)
            return "failed"
        finally:
            if self.current is job:
                self.current = None


_worker: HealingWorker | None = None


def start_worker() -> HealingWorker | None:
    global _worker
    if not get_settings().healing_worker_enabled:
        log.info("Healing worker disabled (HEALING_WORKER_ENABLED=false)")
        return None
    if _worker is None:
        _worker = HealingWorker()
    _worker.start()
    return _worker


def stop_worker() -> None:
    global _worker
    if _worker is not None:
        _worker.stop()
        _worker = None


def get_worker() -> HealingWorker | None:
    return _worker
