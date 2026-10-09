"""Shared plumbing for the orchestration check suites.

    from orchestration_fixture import Suite
    suite = Suite("core")
    ...
    suite.check("name", ok, detail)
    suite.finish()   # cleans up and exits non-zero on failure

Cleanup is by watermark: every orchestration row this organisation gained after
the suite started — requests, workflows, jobs and everything hanging off them,
the audit events (through the transaction-scoped maintenance hatch; deleting the
tail keeps the hash chain valid), drill writes and diagnostic operation stats.
Run suites one at a time, and not against an organisation a live orchestrating
backend is serving.
"""
from __future__ import annotations

import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable

_BACKEND_DIR = Path(__file__).resolve().parents[1]
_PROJECT_ROOT = _BACKEND_DIR.parent
for candidate in (_PROJECT_ROOT, _BACKEND_DIR):
    if str(candidate) not in sys.path:
        sys.path.insert(0, str(candidate))

from Backend.db import db_cursor, fetch_one  # noqa: E402

# Suite output uses arrows and dashes; a Windows console codec must not crash a run.
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(errors="replace")
    except Exception:  # noqa: BLE001
        pass


def _max(table: str) -> int:
    return int((fetch_one(f"SELECT COALESCE(max(id), 0) AS m FROM {table}") or {}).get("m") or 0)


class Suite:
    def __init__(self, name: str):
        self.name = name
        self.passed = 0
        self.failed = 0
        self.failures: list[str] = []
        from Backend.orchestration import control_plane

        self.tenant = control_plane.tenant_from_request()
        self.org = self.tenant.organization_id
        self.watermark = Watermark(organization_id=self.org)
        self.marks = self.watermark.marks
        self.started = time.time()

    # -- reporting ---------------------------------------------------------

    def section(self, title: str) -> None:
        print(f"\n{title}")

    def check(self, name: str, ok: bool, detail: Any = "") -> bool:
        print(f"  {'PASS' if ok else 'FAIL'}  {name}" + (f" -- {detail}" if detail not in ("", None) else ""))
        if ok:
            self.passed += 1
        else:
            self.failed += 1
            self.failures.append(name)
        return ok

    # -- helpers -----------------------------------------------------------

    @staticmethod
    def wait_until(predicate: Callable[[], Any], timeout_s: float = 30.0, poll_s: float = 0.1) -> Any:
        deadline = time.monotonic() + timeout_s
        while True:
            value = predicate()
            if value:
                return value
            if time.monotonic() >= deadline:
                return value
            time.sleep(poll_s)

    @staticmethod
    def job(job_id: int) -> dict[str, Any]:
        from Backend.orchestration import store

        return store.get_job(job_id) or {}

    def wait_status(self, job_id: int, statuses: set[str], timeout_s: float = 30.0) -> dict[str, Any]:
        return self.wait_until(lambda: (lambda j: j if j.get("status") in statuses else None)(self.job(job_id)),
                               timeout_s) or self.job(job_id)

    @staticmethod
    def drill_writes(job_uid: str) -> int:
        row = fetch_one("SELECT count(*) AS n FROM orch_drill_writes WHERE job_uid::text = %s", [str(job_uid)])
        return int(row["n"])

    @staticmethod
    def raises(fn: Callable, *args, **kwargs):
        try:
            fn(*args, **kwargs)
        except Exception as exc:  # noqa: BLE001
            return exc
        return None

    # -- cleanup -----------------------------------------------------------

    def cleanup(self) -> None:
        self.watermark.cleanup()

    def finish(self) -> None:
        try:
            self.cleanup()
            leftovers = fetch_one("SELECT count(*) AS n FROM orch_requests WHERE id > %s AND organization_id = %s",
                                  [self.marks["orch_requests"], self.org])["n"]
            self.check("cleanup removed every request this suite created", leftovers == 0, f"{leftovers} left")
        except Exception as exc:  # noqa: BLE001
            self.check("cleanup", False, f"{type(exc).__name__}: {exc}")
        print()
        if self.failed:
            print(f"{self.failed} FAILED, {self.passed} passed")
            for name in self.failures:
                print(f"   - {name}")
            sys.stdout.flush()
            import os

            os._exit(1)
        print(f"ALL PASS ({self.passed} passed)")
        sys.stdout.flush()
        import os

        os._exit(0)  # daemon worker threads must not keep the process alive


class Watermark:
    """Everything orchestration wrote after this point, removable in one call.

    For any suite that drives migrated endpoints: the jobs its requests became,
    their workflows, events, outbox and queue rows, provenance, drill writes,
    model-usage rows and the audit tail (through the maintenance hatch — deleting
    the tail keeps the hash chain valid). Run suites one at a time.
    """

    TABLES = ("orch_requests", "audit_events", "orch_drill_writes", "usage_events", "ai_provenance",
              "dependency_health_events")

    def __init__(self, organization_id: int | None = None):
        self.org = organization_id
        self.marks = {t: _max(t) for t in self.TABLES}

    def cleanup(self) -> None:
        from Backend.orchestration import cache, runtime

        # Anything still running in this process is cancelled first, so no thread
        # writes a row after it is deleted.
        for job_id in runtime.running_job_ids():
            runtime.cancel_in_process(job_id, "suite cleanup")
        deadline = time.monotonic() + 15
        while runtime.running_job_ids() and time.monotonic() < deadline:
            time.sleep(0.1)
        org_clause = "AND organization_id = %s" if self.org is not None else ""
        org_param = [self.org] if self.org is not None else []
        with db_cursor(commit=True) as cur:
            cur.execute(f"SELECT id FROM orch_requests WHERE id > %s {org_clause}", [self.marks["orch_requests"], *org_param])
            requests = [r["id"] for r in cur.fetchall()]
            cur.execute("SELECT id FROM orch_jobs WHERE request_id = ANY(%s)", [requests])
            jobs = [r["id"] for r in cur.fetchall()]
            # Outbox before jobs: the relay locks an outbox row and then its job.
            cur.execute("DELETE FROM orch_outbox WHERE job_id = ANY(%s)", [jobs])
            cur.execute("DELETE FROM orch_queue_items WHERE job_id = ANY(%s)", [jobs])
            cur.execute("DELETE FROM ai_provenance WHERE job_id = ANY(%s) OR id > %s",
                        [jobs, self.marks["ai_provenance"]])
            cur.execute("UPDATE orch_requests SET workflow_id = NULL WHERE id = ANY(%s)", [requests])
            cur.execute("DELETE FROM orch_jobs WHERE id = ANY(%s)", [jobs])  # events and tasks cascade
            cur.execute("DELETE FROM orch_workflows WHERE request_id = ANY(%s)", [requests])
            cur.execute("DELETE FROM orch_requests WHERE id = ANY(%s)", [requests])
            cur.execute("DELETE FROM orch_drill_writes WHERE id > %s", [self.marks["orch_drill_writes"]])
            cur.execute("DELETE FROM usage_events WHERE id > %s AND event_type = 'model_call'", [self.marks["usage_events"]])
            cur.execute("DELETE FROM operation_stats WHERE operation LIKE %s", ["system.%"])
            cur.execute("SET LOCAL madhav.audit_maintenance = 'on'")
            cur.execute("DELETE FROM audit_events WHERE id > %s", [self.marks["audit_events"]])
        store_ = cache.get_cache()
        if hasattr(store_, "clear"):
            store_.clear()


def clean_on_exit() -> Watermark:
    """Register an orchestration cleanup for when this suite's process exits."""
    import atexit

    mark = Watermark()

    def _run() -> None:
        try:
            mark.cleanup()
        except Exception as exc:  # noqa: BLE001
            print(f"  (orchestration cleanup failed: {type(exc).__name__}: {exc})")

    atexit.register(_run)
    return mark


def collect(frames, *, limit: int | None = None, until: Callable[[str], bool] | None = None) -> list[str]:
    out = []
    for frame in frames:
        out.append(frame)
        if limit is not None and len(out) >= limit:
            break
        if until is not None and until(frame):
            break
    return out


def parse(frame: str) -> tuple[str | None, dict[str, Any] | None]:
    import json

    event, data = None, None
    for line in frame.splitlines():
        if line.startswith("event: "):
            event = line[7:]
        elif line.startswith("data: "):
            try:
                data = json.loads(line[6:])
            except ValueError:
                data = None
    return event, data


def in_thread(fn: Callable, *args, **kwargs) -> threading.Thread:
    t = threading.Thread(target=fn, args=args, kwargs=kwargs, daemon=True)
    t.start()
    return t
