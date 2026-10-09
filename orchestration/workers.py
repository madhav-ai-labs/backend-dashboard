"""§8 / §18 / §34 — the FAST · AI · HEAVY worker pools and the threads that keep
the platform honest: the outbox relay, the watchdog, health probes and the
autoscaler.

In-process threads, because this deployment is a single uvicorn process and the
AI pool must share the one model gate (`llm/scheduler.py`). Nothing here assumes
it is the only process, though: claims are compare-and-set, the queue pop is
SKIP LOCKED, and the watchdog only reclaims a job whose lease has expired — so a
second API process or a separate worker process is additive.

    Pool          claims from     notes
    FAST          queue:fast      small bounded work
    AI            queue:ai        P0 work at once, always — one worker is kept
                                  free for it; P1 background next; P2/P3 (healing,
                                  bulk, late research tiers) only once the model
                                  gate has been idle for the cooldown — background
                                  work consumes capacity no lawyer is using
    HEAVY         queue:heavy     corpus search, extraction, export — also
                                  bounded by the Resource Manager's slots

Watchdog, every few seconds:
  * renews the lease of every job running in THIS process (a 3-minute model call
    has no checkpoint to heartbeat from) and relays a cancel requested elsewhere;
  * marks a job whose deadline passed as timed out;
  * expires detached jobs that waited past their queue TTL;
  * reclaims jobs whose lease expired (a worker or process died): RUNNING goes
    back to the queue with backoff, COMMITTING goes to the dead-letter queue for
    review, because it may already have written.

Autoscaler (§18), every ten seconds: `weighted_load = Σ queued work units ÷
capacity`, pool sizes move between their configured size and MAX_WORKERS. The AI
pool is capped at the gate's capacity + 1: threads beyond that could only wait
on the model.

Reserved capacity (§34): an organisation granted reserved workers gets extra
threads that prefer its jobs and take anyone's when it has none.

Maintenance, every `MAINTENANCE_INTERVAL_SECONDS` (fifteen minutes): due
deletions, expired exports and old job records — see `maintenance.py`.
"""
from __future__ import annotations

import logging
import math
import threading
import time
from typing import Any

from Backend.config import get_settings
from Backend.db import db_cursor, execute, fetch_all
from Backend.orchestration import audit, control_plane, outbox, runtime, store
from Backend.orchestration.contracts import AuditEventType, JobStatus, OrchestrationError, QueueClass
from Backend.orchestration.queues import get_queue

log = logging.getLogger("madhav.orchestration.workers")

RELAY_INTERVAL_S = 0.5
WATCHDOG_INTERVAL_S = 5.0
AUTOSCALE_INTERVAL_S = 10.0
MAINTENANCE_FIRST_DELAY_S = 60.0
IDLE_POLL_S = 1.0

_wake = threading.Condition()


def wake() -> None:
    """New work may be available: wake the relay and idle workers now."""
    with _wake:
        _wake.notify_all()


def _sleep(seconds: float, stop: threading.Event) -> None:
    with _wake:
        if not stop.is_set():
            _wake.wait(seconds)


class Pool:
    def __init__(self, supervisor: "Supervisor", queue_class: QueueClass, size: int, *, max_size: int):
        self.supervisor = supervisor
        self.queue_class = queue_class
        self.base_size = max(0, size)
        self.max_size = max(self.base_size, max_size)
        self.target = self.base_size
        self._threads: dict[str, threading.Thread] = {}
        self._reserved: dict[str, int] = {}
        self._lock = threading.Lock()
        self._n = 0
        self.busy = 0
        #: AI pool: workers running P1+ work. Capped at size - 1 (see `_pop`).
        self.background_busy = 0

    def _spawn(self, reserved_for: int | None = None) -> None:
        self._n += 1
        name = f"orch-{self.queue_class.value}-{self._n}" + (f"-org{reserved_for}" if reserved_for else "")
        thread = threading.Thread(target=self._run, args=(name, reserved_for), name=name, daemon=True)
        self._threads[name] = thread
        if reserved_for is not None:
            self._reserved[name] = reserved_for
        thread.start()

    def resize(self) -> None:
        with self._lock:
            general = [n for n in self._threads if n not in self._reserved]
            while len(general) < self.target:
                self._spawn()
                general = [n for n in self._threads if n not in self._reserved]
            # Shrinking is cooperative: a surplus thread exits when it next finds
            # nothing to do (see `_surplus`).
            reserved = control_plane.reserved_capacity()
            for org, pools in reserved.items():
                want = int(pools.get(self.queue_class.value, 0))
                have = sum(1 for o in self._reserved.values() if o == org)
                for _ in range(max(0, want - have)):
                    self._spawn(reserved_for=org)

    def _surplus(self, name: str) -> bool:
        with self._lock:
            if name in self._reserved:
                return False
            general = [n for n in self._threads if n not in self._reserved]
            if len(general) > self.target and general and general[-1] == name:
                self._threads.pop(name, None)
                return True
            return False

    def size(self) -> int:
        with self._lock:
            return len(self._threads)

    def _pop(self, reserved_for: int | None):
        backend = get_queue()
        if self.queue_class is not QueueClass.AI:
            return backend.pop(self.queue_class.value, reserved_for=reserved_for)
        # P0 — a person asked for this — is always taken first.
        item = backend.pop(self.queue_class.value, max_gate_priority=0, reserved_for=reserved_for)
        if item is not None:
            return item
        with self._lock:
            if len(self._threads) > 1 and self.background_busy >= len(self._threads) - 1:
                # One AI worker always stays free for P0 work, so a lawyer's click
                # never waits for a background job to finish before it can start.
                return None
            # Counted here, in the same critical section as the check, and
            # before the queue is asked. Checking first and counting only once
            # the job was running let two idle workers both see "nobody is on
            # background work" and both take some, leaving none free.
            self.background_busy += 1
        item = None
        try:
            from Backend.llm.scheduler import get_gate
            from Backend.orchestration.contracts import DependencyState
            from Backend.orchestration.health import get_health

            if get_health().state("ollama") is DependencyState.UNAVAILABLE:
                # Background model work waits out an outage instead of burning
                # through its retries against a model that is not there.
                return None
            item = backend.pop(self.queue_class.value, max_gate_priority=1, reserved_for=reserved_for)
            if item is None and get_gate().idle_for(get_settings().model_idle_cooldown_seconds):
                item = backend.pop(self.queue_class.value, max_gate_priority=3, reserved_for=reserved_for)
            return item
        finally:
            # The place is kept only by a background job that was actually
            # taken: `_run` gives it back when that job ends. Nothing found, or
            # a P0 job that arrived meanwhile, gives it back now.
            if item is None or item.gate_priority <= 0:
                with self._lock:
                    self.background_busy -= 1

    def _run(self, name: str, reserved_for: int | None) -> None:
        worker_id = f"{runtime_worker_prefix()}:{name}"
        stop = self.supervisor.stop_event
        while not stop.is_set():
            try:
                item = self._pop(reserved_for)
            except Exception as exc:
                log.warning("%s could not claim work: %s", name, exc)
                _sleep(IDLE_POLL_S * 3, stop)
                continue
            if item is None:
                if self._surplus(name):
                    return
                _sleep(IDLE_POLL_S, stop)
                continue
            # A background job's place was counted when it was claimed (`_pop`).
            background = self.queue_class is QueueClass.AI and item.gate_priority > 0
            with self._lock:
                self.busy += 1
            try:
                runtime.execute_job(item.job_id, worker_id)
            except Exception:
                log.exception("%s crashed running job %s", name, item.job_id)
            finally:
                with self._lock:
                    self.busy -= 1
                    self.background_busy -= int(background)


def runtime_worker_prefix() -> str:
    from Backend.orchestration.request_manager import WORKER_ID

    return WORKER_ID


class Supervisor:
    def __init__(self) -> None:
        settings = get_settings()
        self.stop_event = threading.Event()
        self.started = False
        max_workers = max(1, int(settings.max_workers))
        from Backend.llm.scheduler import get_gate

        ai_cap = get_gate().stats()["capacity"] + 1
        self.pools = {
            QueueClass.FAST: Pool(self, QueueClass.FAST, settings.fast_workers, max_size=max_workers),
            QueueClass.AI: Pool(self, QueueClass.AI, min(settings.ai_workers, ai_cap), max_size=min(max_workers, ai_cap)),
            QueueClass.HEAVY: Pool(self, QueueClass.HEAVY, settings.heavy_workers, max_size=max_workers),
        }
        self._threads: list[threading.Thread] = []
        self.last_watchdog: dict[str, Any] = {}
        self.last_maintenance: dict[str, Any] = {}
        self.last_probe_at = 0.0

    def start(self) -> None:
        if self.started:
            return
        self.started = True
        self.stop_event.clear()
        for pool in self.pools.values():
            with pool._lock:  # threads from a previous start have exited
                pool._threads.clear()
                pool._reserved.clear()
            pool.resize()
        for target, name in ((self._relay_loop, "orch-relay"), (self._watchdog_loop, "orch-watchdog"),
                             (self._autoscale_loop, "orch-autoscaler"), (self._probe_loop, "orch-health"),
                             (self._maintenance_loop, "orch-maintenance")):
            thread = threading.Thread(target=target, name=name, daemon=True)
            thread.start()
            self._threads.append(thread)
        log.info("Orchestration workers started: %s",
                 {k.value: p.size() for k, p in self.pools.items()})

    def stop(self, timeout_s: float = 5.0) -> None:
        self.stop_event.set()
        # Jobs mid-flight are handed back to the queue (attempt refunded), not
        # finished late or recorded as cancelled.
        runtime.shutdown_in_process("the server is shutting down")
        wake()
        try:
            from Backend.llm.scheduler import get_gate

            get_gate().wake()
        except Exception:
            pass
        deadline = time.monotonic() + timeout_s
        for thread in self._threads:
            thread.join(max(0.0, deadline - time.monotonic()))
        while runtime.running_job_ids() and time.monotonic() < deadline:
            time.sleep(0.05)
        self._threads = []
        self.started = False

    # -- loops -------------------------------------------------------------

    def _relay_loop(self) -> None:
        while not self.stop_event.is_set():
            try:
                delivered = outbox.deliver_batch()
                if delivered:
                    wake()
                    continue
            except Exception as exc:
                log.warning("Outbox relay pass failed: %s", exc)
            _sleep(RELAY_INTERVAL_S, self.stop_event)

    def _watchdog_loop(self) -> None:
        while not self.stop_event.is_set():
            try:
                self.last_watchdog = watchdog_pass()
            except Exception as exc:
                log.warning("Watchdog pass failed: %s", exc)
            self.stop_event.wait(WATCHDOG_INTERVAL_S)

    def _autoscale_loop(self) -> None:
        while not self.stop_event.is_set():
            try:
                autoscale(self)
            except Exception as exc:
                log.warning("Autoscaler pass failed: %s", exc)
            self.stop_event.wait(AUTOSCALE_INTERVAL_S)

    def _probe_loop(self) -> None:
        from Backend.orchestration.health import get_health

        while not self.stop_event.is_set():
            try:
                get_health().probe_all()
                self.last_probe_at = time.time()
            except Exception as exc:
                log.warning("Health probe pass failed: %s", exc)
            self.stop_event.wait(max(5.0, float(get_settings().health_probe_seconds)))

    def _maintenance_loop(self) -> None:
        """Retention, export and job-record housekeeping (`maintenance.py`).

        Its own thread, not a watchdog step: the watchdog renews leases every
        few seconds and must never wait behind a purge. The first pass waits a
        minute, so a restart is not also a sweep.
        """
        from Backend.orchestration import maintenance

        self.stop_event.wait(MAINTENANCE_FIRST_DELAY_S)
        while not self.stop_event.is_set():
            interval = float(get_settings().maintenance_interval_seconds)
            if interval <= 0:
                self.stop_event.wait(60.0)
                continue
            try:
                self.last_maintenance = maintenance.run_once()
            except Exception as exc:
                log.warning("Maintenance pass failed: %s", exc)
            self.stop_event.wait(max(30.0, interval))

    def stats(self) -> dict[str, Any]:
        return {
            "started": self.started,
            "pools": {k.value: {"size": p.size(), "target": p.target, "base": p.base_size, "max": p.max_size,
                                "busy": p.busy, "background_busy": p.background_busy} for k, p in self.pools.items()},
            "watchdog": self.last_watchdog,
            "maintenance": self.last_maintenance,
        }


# ---------------------------------------------------------------------------
# Watchdog
# ---------------------------------------------------------------------------

def watchdog_pass() -> dict[str, int]:
    renewed = _renew_in_process()
    expired = _expire_queued()
    reclaimed, dead = _reclaim_expired_leases()
    return {"renewed": renewed, "expired": expired, "reclaimed": reclaimed, "dead_lettered": dead}


def _renew_in_process() -> int:
    renewed = 0
    for job_id in runtime.running_job_ids():
        with runtime._registry_lock:
            ctx = runtime._running.get(job_id)
        if ctx is None:
            continue
        beat = store.heartbeat(job_id, ctx.worker_id, runtime.LEASE_S)
        if beat is None:
            continue
        renewed += 1
        ctx.adopt_priority(beat)
        if beat.get("cancel_requested") and not ctx.cancel.is_set():
            ctx.cancel.set(beat.get("cancel_reason") or "cancelled")
        deadline = beat.get("deadline_at")
        if deadline is not None and deadline < store.now() and not ctx.cancel.is_set():
            ctx.timed_out = True
            ctx.cancel.set(f"{ctx.op.name} exceeded its {ctx.op.timeout_s:.0f}s limit")
    return renewed


def _expire_queued() -> int:
    rows = execute(
        """
        UPDATE orch_jobs SET status = 'expired', error_code = 'timeout',
               error_detail = 'Waited in the queue longer than this work is useful for.',
               finished_at = NOW(), updated_at = NOW()
        WHERE status IN ('queued', 'retrying') AND expires_at IS NOT NULL AND expires_at < NOW()
        RETURNING id, job_uid::text AS job_uid, workflow_id, step_key, organization_id, operation, depends_on, queue_class
        """
    ) or []
    backend = get_queue()
    for row in rows:
        backend.remove(row["id"])
        with db_cursor(commit=True) as cur:
            audit.write(cur, AuditEventType.JOB_FAILED, organization_id=row["organization_id"], resource_type="job",
                        resource_id=row["job_uid"], job_id=row["id"],
                        metadata={"operation": row["operation"], "code": "expired"})
            from Backend.orchestration import workflow_engine

            workflow_engine.on_job_finished(cur, row, JobStatus.EXPIRED, None)
    return len(rows)


def _reclaim_expired_leases() -> tuple[int, int]:
    local = set(runtime.running_job_ids())
    rows = fetch_all(
        """
        SELECT id FROM orch_jobs
        WHERE status IN ('running', 'committing') AND locked_until IS NOT NULL AND locked_until < NOW()
        ORDER BY id LIMIT 100
        """
    )
    reclaimed = dead = 0
    for r in rows:
        if r["id"] in local:
            continue
        outcome = reclaim(r["id"])
        if outcome == "retrying":
            reclaimed += 1
        elif outcome == "dead_letter":
            dead += 1
    if reclaimed:
        wake()
    return reclaimed, dead


def reclaim(job_id: int) -> str | None:
    """A job whose worker is gone. RUNNING retries; COMMITTING needs a person."""
    from Backend.orchestration import workflow_engine

    with db_cursor(commit=True) as cur:
        cur.execute(
            f"SELECT * FROM orch_jobs WHERE id = %s AND status IN ('running', 'committing') "
            f"AND locked_until < NOW() FOR UPDATE SKIP LOCKED",
            [job_id],
        )
        row = cur.fetchone()
        if not row:
            return None
        job = dict(row)
        org = job["organization_id"]
        if job["status"] == JobStatus.COMMITTING.value:
            cur.execute(
                "UPDATE orch_jobs SET status = 'dead_letter', error_code = 'commit_interrupted', "
                "error_detail = 'The worker was lost while saving; review before replaying.', locked_by = NULL, "
                "locked_until = NULL, finished_at = NOW(), updated_at = NOW() WHERE id = %s", [job_id])
            audit.write(cur, AuditEventType.JOB_DEAD_LETTERED, organization_id=org, resource_type="job",
                        resource_id=str(job["job_uid"]), job_id=job_id,
                        metadata={"operation": job["operation"], "code": "commit_interrupted", "reclaimed": True})
            workflow_engine.on_job_finished(cur, job, JobStatus.DEAD_LETTER, None)
            return "dead_letter"
        # An attached job whose process died never got to fall back to anyone:
        # it earns one detached retry beyond its budget (§36 "API instance lost").
        budget = job["max_attempts"] + (1 if job["execution_mode"] == "attached" else 0)
        if job["attempts"] < budget:
            delay = runtime._backoff_s(job["attempts"])
            cur.execute(
                "UPDATE orch_jobs SET status = 'retrying', execution_mode = 'detached', locked_by = NULL, "
                "locked_until = NULL, error_code = 'internal', error_detail = 'The worker running this was lost.', "
                "next_attempt_at = NOW() + make_interval(secs => %s), updated_at = NOW() WHERE id = %s",
                [delay, job_id])
            store.insert_outbox(cur, job_id=job_id, queue_class=job["queue_class"], delay_s=delay)
            audit.write(cur, AuditEventType.JOB_FAILED, organization_id=org, resource_type="job",
                        resource_id=str(job["job_uid"]), job_id=job_id,
                        metadata={"operation": job["operation"], "code": "worker_lost", "retrying": True})
            return "retrying"
        cur.execute(
            "UPDATE orch_jobs SET status = 'dead_letter', error_code = 'internal', "
            "error_detail = 'The worker was lost and the retry budget is spent.', locked_by = NULL, "
            "locked_until = NULL, finished_at = NOW(), updated_at = NOW() WHERE id = %s", [job_id])
        audit.write(cur, AuditEventType.JOB_DEAD_LETTERED, organization_id=org, resource_type="job",
                    resource_id=str(job["job_uid"]), job_id=job_id,
                    metadata={"operation": job["operation"], "code": "worker_lost"})
        workflow_engine.on_job_finished(cur, job, JobStatus.DEAD_LETTER, None)
        return "dead_letter"


# ---------------------------------------------------------------------------
# Autoscaling (§18)
# ---------------------------------------------------------------------------

def weighted_load(queue_class: QueueClass) -> float:
    from Backend.orchestration.resources import get_resources

    rows = fetch_all(
        """
        SELECT resource_profile FROM orch_jobs
        WHERE queue_class = %s AND status IN ('queued', 'retrying', 'running', 'committing')
        LIMIT 5000
        """,
        [queue_class.value],
    )
    from Backend.orchestration.contracts import ResourceProfile

    units = 0.0
    for r in rows:
        raw = r["resource_profile"] or {}
        units += ResourceProfile(**{k: v for k, v in raw.items() if k in ResourceProfile.__dataclass_fields__}).work_units
    # Normalise to "how many workers' worth of work": a unit of work is one
    # CPU-second, and a worker is one CPU-second per second of a minute's window.
    capacity = max(1.0, get_resources().pool_capacity(queue_class))
    return units / 60.0 / capacity


def autoscale(supervisor: Supervisor) -> dict[str, int]:
    targets = {}
    for klass, pool in supervisor.pools.items():
        load = weighted_load(klass)
        desired = max(pool.base_size, min(pool.max_size, math.ceil(load * max(1, pool.base_size))))
        pool.target = desired
        pool.resize()
        targets[klass.value] = desired
    return targets


# ---------------------------------------------------------------------------
# The process-wide supervisor
# ---------------------------------------------------------------------------

_supervisor: Supervisor | None = None
_sup_lock = threading.Lock()


def get_supervisor() -> Supervisor:
    global _supervisor
    with _sup_lock:
        if _supervisor is None:
            _supervisor = Supervisor()
        return _supervisor


def start() -> Supervisor | None:
    if not get_settings().orchestration_workers_enabled:
        log.info("Orchestration workers disabled (ORCHESTRATION_WORKERS_ENABLED=false); detached jobs stay queued.")
        return None
    sup = get_supervisor()
    sup.start()
    return sup


def stop() -> None:
    global _supervisor
    with _sup_lock:
        sup = _supervisor
    if sup is not None:
        sup.stop()
