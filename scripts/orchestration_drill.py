"""The §36 recovery drill — a game day for request orchestration, runnable any time.

Each scenario breaks something the way production breaks, then checks the
platform recovered on its own, with nothing lost and nothing done twice:

    1  queue backend state lost      the queue is wiped mid-flight; Postgres rebuilds it
    2  worker lost mid-job           a worker dies holding a lease; the job retries, commits once
    3  API instance lost             an attached job's process dies; it retries detached, and
                                     the client's retry with the same Idempotency-Key reattaches
    4  model provider lost           the model's breaker opens; calls fail fast, and the
                                     platform refuses model work it cannot serve
    5  database connection spike     admission refuses new heavy work before the pool is exhausted
    6  queue spike                   one tenant floods the queue; another is still served promptly,
                                     and background work past the soft limit is slowed, not refused

Runs against two throwaway drill organisations with the `system.*` diagnostic
operations — no model, no corpus, no customer data — in this process, with its
own worker pools. Run it against an idle development database, not one a live
orchestrating backend is serving. Self-cleaning.

    python Backend/scripts/orchestration_drill.py
"""
from __future__ import annotations

import sys
import time
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from Backend.db import db_cursor, execute, fetch_one, init_pool  # noqa: E402

RESULTS: list[tuple[str, str, bool, str]] = []


def record(scenario: str, check: str, ok: bool, detail: str = "") -> None:
    RESULTS.append((scenario, check, ok, detail))
    print(f"  {'PASS' if ok else 'FAIL'}  {check}" + (f" -- {detail}" if detail else ""))


def wait_until(predicate, timeout_s: float = 30.0):
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.2)
    return predicate()


def main() -> int:
    init_pool()
    from Backend.orchestration import events, outbox, recovery, request_manager as rm, runtime, store, workers
    from Backend.orchestration.contracts import OrchestrationError, TenantContext
    from Backend.orchestration.queues import get_queue

    runtime.BACKOFF_BASE_S = 0.5
    runtime.BACKOFF_CAP_S = 3.0
    suffix = uuid.uuid4().hex[:8]
    orgs = []
    for label in ("a", "b"):
        rows = execute(
            "INSERT INTO organizations (name, slug, org_type, plan_type, status, metadata) "
            "VALUES (%s, %s, 'firm', 'default', 'active', %s::jsonb) RETURNING id",
            [f"Orchestration drill {label.upper()}", f"orchestration-drill-{label}-{suffix}", '{"drill": true}'],
        )
        orgs.append(int(rows[0]["id"]))
    # Member-less drill organizations, driven as platform work: the drill's
    # operations are operator tooling, and no person's workspace is involved.
    tenant_a = TenantContext(organization_id=orgs[0], user_id=None, plan_type="default", role="owner", system=True)
    tenant_b = TenantContext(organization_id=orgs[1], user_id=None, plan_type="default", role="owner", system=True)

    def writes(job_uid) -> int:
        return int(fetch_one("SELECT count(*) AS n FROM orch_drill_writes WHERE job_uid::text = %s", [str(job_uid)])["n"])

    try:
        # --------------------------------------------------------------
        print("\n[1] Queue backend state lost")
        workers.stop()
        handles = [rm.submit("system.fast", {"write": True, "note": "drill-queue-loss"}, tenant_a) for _ in range(5)]
        outbox.deliver_batch()
        lost = get_queue().clear()
        record("queue", "the queue backend was wiped with work in it", lost >= 5, f"{lost} items dropped")
        rebuilt = recovery.rebuild_queue()
        record("queue", "recovery rebuilt it from Postgres", rebuilt >= 5, f"{rebuilt} items")
        workers.start()
        done = wait_until(lambda: all(store.get_job(h.job["id"])["status"] == "succeeded" for h in handles), 40)
        record("queue", "every job completed", bool(done))
        record("queue", "each committed exactly once", all(writes(h.job_uid) == 1 for h in handles),
               str([writes(h.job_uid) for h in handles]))

        # --------------------------------------------------------------
        print("\n[2] Worker lost mid-job")
        workers.stop()
        h = rm.submit("system.fast", {"write": True, "note": "drill-worker-loss"}, tenant_a)
        store.claim(h.job["id"], "drill-dead-worker", 60, deadline_s=None)
        execute("UPDATE orch_jobs SET locked_until = NOW() - INTERVAL '1 second' WHERE id = %s", [h.job["id"]])
        workers.start()
        workers.watchdog_pass()
        row = wait_until(lambda: (lambda j: j if j["status"] == "succeeded" else None)(store.get_job(h.job["id"])), 40)
        row = row or store.get_job(h.job["id"])
        record("worker", "the lost job was reclaimed and completed", row["status"] == "succeeded", row["status"])
        record("worker", "on its second attempt, committing once", row["attempts"] == 2 and writes(h.job_uid) == 1,
               f"attempts {row['attempts']}, writes {writes(h.job_uid)}")

        # --------------------------------------------------------------
        print("\n[3] API instance lost")
        key = f"drill-{suffix}"
        h = rm.submit("system.attached", {"tokens": 5, "token_delay_s": 0.01, "write": True, "note": "drill-api-loss"},
                      tenant_a, idempotency_key=key, start=False)
        store.claim(h.job["id"], "drill-dead-api", 60, deadline_s=None)
        execute("UPDATE orch_jobs SET locked_until = NOW() - INTERVAL '1 second' WHERE id = %s", [h.job["id"]])
        workers.watchdog_pass()
        row = wait_until(lambda: (lambda j: j if j["status"] == "succeeded" else None)(store.get_job(h.job["id"])), 40)
        row = row or store.get_job(h.job["id"])
        record("api", "the attached job whose process died was retried detached and completed",
               row["status"] == "succeeded" and row["execution_mode"] == "detached", f"{row['status']} {row['execution_mode']}")
        record("api", "committing exactly once", writes(h.job_uid) == 1)
        again = rm.submit("system.attached", {"tokens": 5, "token_delay_s": 0.01, "write": True, "note": "drill-api-loss"},
                          tenant_a, idempotency_key=key)
        frames = list(rm.stream(again))
        record("api", "the client's retry with the same Idempotency-Key reattaches to the same job",
               again.replayed and again.job_uid == h.job_uid)
        record("api", "and its view replays the job to done", any("event: done" in f for f in frames))

        # --------------------------------------------------------------
        print("\n[4] Model provider lost")
        from Backend.config import get_settings
        from Backend.llm import adapter
        from Backend.orchestration.breakers import get_breaker, reset_breakers
        from Backend.orchestration.contracts import DependencyState
        from Backend.orchestration.health import get_health

        model = get_settings().ollama_model
        calls = []
        real_stream = adapter._stream_ollama

        def refused(*a, **k):
            calls.append(1)
            import httpx

            raise httpx.ConnectError("Connection refused")
            yield  # pragma: no cover

        adapter._stream_ollama = refused
        reset_breakers()
        try:
            for _ in range(5):
                h = rm.submit("system.attached", {"tokens": 1, "use_model": True, "prompt": f"drill {uuid.uuid4()}"}, tenant_a)
                list(rm.stream(h))
            breaker = get_breaker(f"model:{model}")
            record("model", "repeated connection failures opened the model's breaker", breaker.state == "open", breaker.state)
            before = len(calls)
            h = rm.submit("system.attached", {"tokens": 1, "use_model": True, "prompt": "drill fail fast"}, tenant_a)
            list(rm.stream(h))
            row = store.get_job(h.job["id"])
            record("model", "the next call fails fast, classified, without touching the model",
                   len(calls) == before and row["status"] == "failed" and row["error_code"] == "dependency_unavailable",
                   f"{row['status']} {row['error_code']}")
            record("model", "the health registry already shows the model unavailable",
                   get_health().state(f"model:{model}") is DependencyState.UNAVAILABLE)
        finally:
            adapter._stream_ollama = real_stream
            reset_breakers()
            get_health().set(f"model:{model}", DependencyState.AVAILABLE, "restored after the drill", breaker="closed")

        # --------------------------------------------------------------
        print("\n[5] Database connection spike")
        import Backend.db as db_module

        real_stats = db_module.pool_stats
        db_module.pool_stats = lambda: {"in_use": 9, "max": 10, "idle": 0}
        try:
            rm.submit("system.attached", {"tokens": 1}, tenant_a)
            record("db", "new heavy work is refused before the pool is exhausted", False, "it was admitted")
        except OrchestrationError as err:
            record("db", "new heavy work is refused before the pool is exhausted",
                   err.code == "admission_rejected" and err.retry_after_s is not None, err.as_dict())
        finally:
            db_module.pool_stats = real_stats
        record("db", "and admitted again once the spike passes", rm.submit("system.fast", {}, tenant_a) is not None)

        # --------------------------------------------------------------
        print("\n[6] Queue spike")
        workers.stop()
        get_queue().clear()
        flood = [rm.submit("system.fast", {"flood": i}, tenant_a) for i in range(30)]
        lone = rm.submit("system.fast", {"lone": True}, tenant_b)
        outbox.deliver_batch(limit=1000)
        order = []
        while True:
            item = get_queue().pop("fast")
            if item is None:
                break
            order.append(item.job_id)
        position = order.index(lone.job["id"]) if lone.job["id"] in order else -1
        record("spike", "the other tenant's job is served near the front, not after the flood",
               0 <= position <= 3, f"position {position} of {len(order)}")
        settings = get_settings()
        soft = settings.orchestration_queue_soft_limit
        settings.orchestration_queue_soft_limit = 10
        try:
            throttled = rm.submit("system.fast", {"after_flood": True}, tenant_a)
        finally:
            settings.orchestration_queue_soft_limit = soft
        record("spike", "background work past the soft limit is slowed, not refused",
               throttled.admission.get("lane") == "throttled", throttled.admission)
        for h in flood + [lone, throttled]:
            store.request_cancel(h.job["id"], "drill cleanup")
    finally:
        workers.stop()
        get_queue().clear()
        with db_cursor(commit=True) as cur:
            cur.execute("SELECT id FROM orch_requests WHERE organization_id = ANY(%s)", [orgs])
            requests = [r["id"] for r in cur.fetchall()]
            cur.execute("SELECT id FROM orch_jobs WHERE organization_id = ANY(%s)", [orgs])
            jobs = [r["id"] for r in cur.fetchall()]
            # Outbox before jobs: the relay locks an outbox row and then its job.
            cur.execute("DELETE FROM orch_outbox WHERE job_id = ANY(%s)", [jobs])
            cur.execute("DELETE FROM ai_provenance WHERE organization_id = ANY(%s)", [orgs])
            cur.execute("UPDATE orch_requests SET workflow_id = NULL WHERE id = ANY(%s)", [requests])
            cur.execute("DELETE FROM orch_jobs WHERE id = ANY(%s)", [jobs])
            cur.execute("DELETE FROM orch_workflows WHERE organization_id = ANY(%s)", [orgs])
            cur.execute("DELETE FROM orch_requests WHERE id = ANY(%s)", [requests])
            cur.execute("DELETE FROM orch_drill_writes WHERE organization_id = ANY(%s)", [orgs])
            cur.execute("DELETE FROM usage_events WHERE organization_id = ANY(%s)", [orgs])
            cur.execute("DELETE FROM rate_buckets WHERE bucket_key LIKE ANY(%s)", [[f"%org:{o}%" for o in orgs]])
            cur.execute("DELETE FROM fair_share WHERE tenant_key LIKE ANY(%s)", [[f"%org:{o}%" for o in orgs]])
            cur.execute("SET LOCAL madhav.audit_maintenance = 'on'")
            cur.execute("DELETE FROM audit_events WHERE organization_id = ANY(%s)", [orgs])
            cur.execute("DELETE FROM organizations WHERE id = ANY(%s)", [orgs])

    print("\nRecovery checklist (§36)")
    scenarios = {}
    for scenario, _check, ok, _detail in RESULTS:
        scenarios[scenario] = scenarios.get(scenario, True) and ok
    names = {"queue": "Queue backend state lost", "worker": "Worker lost mid-job", "api": "API instance lost",
             "model": "Model provider lost", "db": "Database connection spike", "spike": "Queue spike"}
    for key, label in names.items():
        print(f"  {'PASS' if scenarios.get(key) else 'FAIL'}  {label}")
    failed = [r for r in RESULTS if not r[2]]
    print(f"\n{'ALL PASS' if not failed else f'{len(failed)} FAILED'} ({len(RESULTS) - len(failed)} checks passed)")
    import os

    sys.stdout.flush()
    os._exit(0 if not failed else 1)


if __name__ == "__main__":
    main()
