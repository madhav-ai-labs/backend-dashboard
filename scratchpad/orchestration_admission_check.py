"""Orchestration admission — quotas, idempotency, fairness, priority, SLO admission, resources.

  * hierarchical quotas refuse at the organisation, user and case levels with a
    429 + Retry-After, audit the refusal, and roll back any bucket they debited;
  * idempotency: an in-flight replay and a completed replay return the same job,
    a different payload under the same key is a 409, an expired key is forgotten,
    and five simultaneous first uses create one request;
  * fair share: one organisation flooding the queue — or the model gate — cannot
    push another organisation's single request to the back;
  * priority is computed, never taken from the client: URGENT from a hearing on
    the matter's calendar, demotion (not rejection) for abusive volume;
  * SLO admission refuses attached work that would wait past its ceiling, throttles
    background work past the soft queue limit, refuses bulk past the hard one, keeps
    database headroom, and refuses work whose hard dependency is down;
  * the Resource Manager refuses work this deployment can never run and routes
    model calls by health and VRAM — with a second local model optional.

Uses `system.*` diagnostic operations and scratch quota rows for a private plan.
Self-cleaning.

    python Backend/scratchpad/orchestration_admission_check.py
"""
from __future__ import annotations

import threading
from dataclasses import replace
from datetime import datetime, timedelta, timezone

from orchestration_fixture import Suite, in_thread

suite = Suite("admission")

from Backend.config import get_settings  # noqa: E402
from Backend.db import db_cursor, execute, fetch_one  # noqa: E402
from Backend.llm.scheduler import ModelGate  # noqa: E402
from Backend.orchestration import (  # noqa: E402
    admission,
    cache,
    control_plane,
    outbox,
    priority,
    registry,
    request_manager as rm,
    store,
)
from Backend.orchestration.contracts import (  # noqa: E402
    DependencyState,
    ExecutionMode,
    OrchestrationError,
    PriorityClass,
    QueueClass,
    ResourceProfile,
    SLOClass,
)
from Backend.orchestration.fairness import FairShare, get_fair_share, set_fair_share  # noqa: E402
from Backend.orchestration.health import get_health  # noqa: E402
from Backend.orchestration.queues import QueueItem, get_queue  # noqa: E402
from Backend.orchestration.resources import ResourceManager  # noqa: E402

PLAN = "orch_admission_check"
settings = get_settings()
tenant = replace(suite.tenant, plan_type=PLAN)
created_event_id = None


def limits(rows: list[tuple[str, str, str, float]]) -> None:
    with db_cursor(commit=True) as cur:
        cur.execute("DELETE FROM quota_limits WHERE plan_type = %s", [PLAN])
        for scope, metric, klass, value in rows:
            cur.execute("INSERT INTO quota_limits (plan_type, scope, metric, queue_class, limit_value) VALUES (%s, %s, %s, %s, %s)",
                        [PLAN, scope, metric, klass, value])
    cache.invalidate("quota_limits")


def refuse(fn, *args, **kwargs) -> OrchestrationError | None:
    err = suite.raises(fn, *args, **kwargs)
    return err if isinstance(err, OrchestrationError) else None


def settle_queued(*handles) -> None:
    execute("UPDATE orch_jobs SET status = 'cancelled' WHERE id = ANY(%s)", [[h.job["id"] for h in handles]])


try:
    # ------------------------------------------------------------------
    suite.section("[1] Hierarchical quotas")
    limits([("user", "concurrent_jobs", "*", 2)])
    a = rm.submit("system.fast", {"n": 1}, tenant, start=False)
    b = rm.submit("system.fast", {"n": 2}, tenant, start=False)
    err = refuse(rm.submit, "system.fast", {"n": 3}, tenant, start=False)
    suite.check("the third concurrent job for a user is refused with quota_exceeded",
                err is not None and err.code == "quota_exceeded" and err.data["quota"]["scope"] == "user",
                err.as_dict() if err else None)
    response = rm.error_response(err)
    suite.check("as HTTP 429 with a Retry-After header",
                response.status_code == 429 and int(response.headers.get("retry-after", "0")) >= 1,
                (response.status_code, response.headers.get("retry-after")))
    suite.check("the refusal is audited", fetch_one(
        "SELECT count(*) AS n FROM audit_events WHERE event_type = 'QUOTA_EXCEEDED' AND id > %s",
        [suite.marks["audit_events"]])["n"] >= 1)
    settle_queued(a, b)
    suite.check("a finished job frees its slot", rm.submit("system.fast", {"n": 4}, tenant, start=False) is not None)
    execute("UPDATE orch_jobs SET status = 'cancelled' WHERE organization_id = %s AND status = 'queued' "
            "AND tenant ->> 'plan_type' = %s", [suite.org, PLAN])

    limits([("case", "concurrent_jobs", "*", 1)])
    case_tenant = replace(tenant, case_uid="orch-check-case")
    first = rm.submit("system.fast", {"case_uid": "orch-check-case"}, case_tenant, start=False)
    err = refuse(rm.submit, "system.fast", {"case_uid": "orch-check-case", "again": True}, case_tenant, start=False)
    suite.check("a second concurrent job on the same case is refused at the case level",
                err is not None and err.data["quota"]["scope"] == "case", err.as_dict() if err else None)
    other_case = rm.submit("system.fast", {"case_uid": "orch-check-other"}, tenant, start=False)
    suite.check("a different case is unaffected", other_case is not None)
    settle_queued(first, other_case)

    limits([("organization", "concurrent_jobs", "ai", 1)])
    busy = rm.submit("system.ai", {"n": 1}, tenant, start=False)
    err = refuse(rm.submit, "system.ai", {"n": 2}, tenant, start=False)
    fast_ok = rm.submit("system.fast", {"n": 5}, tenant, start=False)
    suite.check("a per-class organisation limit refuses AI work but not FAST work",
                err is not None and err.data["quota"]["scope"] == "organization" and fast_ok is not None)
    settle_queued(busy, fast_ok)

    # The user's rate bucket is checked before the case limit, so this refusal
    # happens AFTER a token was taken — and must give it back.
    limits([("user", "requests_per_minute", "*", 3), ("case", "concurrent_jobs", "*", 0)])
    bucket_key = f"rpm:user:{tenant.user_id}"
    execute("DELETE FROM rate_buckets WHERE bucket_key = %s", [bucket_key])
    err = refuse(rm.submit, "system.fast", {"n": 6, "case_uid": "orch-check-case"}, case_tenant, start=False)
    row = fetch_one("SELECT tokens FROM rate_buckets WHERE bucket_key = %s", [bucket_key])
    suite.check("a refused request does not spend the rate bucket (the whole transaction rolls back)",
                err is not None and (row is None or row["tokens"] >= 3 - 1e-6), row)
    limits([("user", "requests_per_minute", "*", 3)])
    execute("DELETE FROM rate_buckets WHERE bucket_key = %s", [bucket_key])
    made = [rm.submit("system.fast", {"rpm": i}, tenant, start=False) for i in range(3)]
    err = refuse(rm.submit, "system.fast", {"rpm": 4}, tenant, start=False)
    suite.check("the fourth request in a minute is refused by the user's token bucket",
                err is not None and err.data["quota"]["metric"] == "requests_per_minute" and err.retry_after_s >= 1,
                err.as_dict() if err else None)
    settle_queued(*made)
    execute("DELETE FROM rate_buckets WHERE bucket_key = %s", [bucket_key])

    limits([("organization", "tokens_per_day", "*", 100)])
    err = refuse(rm.submit, "system.ai", {"tokens": 1}, tenant, start=False)
    suite.check("a daily token budget refuses work whose estimate would exceed it",
                err is not None and err.data["quota"]["metric"] == "tokens_per_day", err.as_dict() if err else None)
    limits([])
    from Backend.orchestration import quotas as quotas_mod

    rows = quotas_mod.usage(tenant)
    suite.check("usage reports every applicable limit with what is used", rows and all("used" in r and "limit" in r for r in rows),
                len(rows))

    # ------------------------------------------------------------------
    suite.section("[2] Idempotency keys")
    key = f"orch-admission-{datetime.now().timestamp()}"
    h1 = rm.submit("system.attached", {"tokens": 30, "token_delay_s": 0.03, "result": "idem"}, tenant, idempotency_key=key)
    h2 = rm.submit("system.attached", {"tokens": 30, "token_delay_s": 0.03, "result": "idem"}, tenant, idempotency_key=key)
    suite.check("an in-flight replay returns the same job, and does not start a second run",
                h2.replayed and h2.job_uid == h1.job_uid and h2.subscription is None)
    rm.stream(h1).close()
    suite.wait_status(h1.job["id"], {"succeeded"}, 15)
    _, outcome = rm.run("system.attached", {"tokens": 30, "token_delay_s": 0.03, "result": "idem"}, tenant, idempotency_key=key)
    suite.check("a completed replay returns the stored result", outcome.get("status") == "succeeded"
                and outcome["result"]["echo"] == "idem")
    runs = fetch_one("SELECT count(*) AS n FROM orch_jobs WHERE request_id = %s", [h1.request["id"]])["n"]
    suite.check("and the work ran once", runs == 1 and fetch_one(
        "SELECT attempts FROM orch_jobs WHERE id = %s", [h1.job["id"]])["attempts"] == 1)
    err = refuse(rm.submit, "system.attached", {"tokens": 31, "result": "different"}, tenant, idempotency_key=key)
    suite.check("the same key with a different payload is a 409 conflict",
                err is not None and err.code == "conflict" and rm.error_response(err).status_code == 409)
    execute("UPDATE orch_requests SET expires_at = NOW() - INTERVAL '1 second' WHERE id = %s", [h1.request["id"]])
    h3 = rm.submit("system.fast", {"result": "after expiry"}, tenant, idempotency_key=key, start=False)
    suite.check("an expired key is forgotten and the request is new", not h3.replayed and h3.job_uid != h1.job_uid)
    settle_queued(h3)

    racing_key = f"orch-race-{datetime.now().timestamp()}"
    results: list[str] = []
    lock = threading.Lock()

    def race():
        h = rm.submit("system.fast", {"race": True}, tenant, idempotency_key=racing_key, start=False)
        with lock:
            results.append(h.job_uid)

    threads = [in_thread(race) for _ in range(5)]
    for t in threads:
        t.join()
    suite.check("five simultaneous first uses of a key create exactly one request",
                len(results) == 5 and len(set(results)) == 1, len(set(results)))
    execute("UPDATE orch_jobs SET status = 'cancelled' WHERE job_uid::text = %s", [results[0]])
    err = refuse(rm.submit, "system.fast", {}, tenant, idempotency_key="x" * 300)
    suite.check("an over-long key is invalid input", err is not None and err.code == "invalid_input")

    # ------------------------------------------------------------------
    suite.section("[3] Fair share — at the queue and at the model gate")
    real_fair = get_fair_share()
    fair = FairShare(persist=False)
    set_fair_share(fair)
    backend = get_queue()
    backend.clear()
    flood, lone = [], None
    for i in range(12):
        h = rm.submit("system.fast", {"flood": i}, tenant, start=False)
        flood.append(h)
    lone = rm.submit("system.fast", {"lone": True}, tenant, start=False)
    execute("UPDATE orch_outbox SET delivered_at = NOW() WHERE job_id = ANY(%s)", [[h.job["id"] for h in flood + [lone]]])
    # Twelve from organisation 900001, then one from 900002 — as tagged by the relay.
    for h in flood:
        item = outbox.queue_item_for({**h.job, "organization_id": 900001, "user_id": 1})
        backend.push(item)
    lone_item = outbox.queue_item_for({**lone.job, "organization_id": 900002, "user_id": 2})
    backend.push(lone_item)
    order = []
    while True:
        it = backend.pop("fast")
        if it is None:
            break
        order.append(it.job_id)
    position = order.index(lone.job["id"]) if lone.job["id"] in order else -1
    suite.check("the other organisation's single job is served within the first two, not thirteenth",
                0 <= position <= 1, f"position {position} of {len(order)}")
    user_a = [fair.tag("queue:fast", organization_id=900003, user_key="user:10", cost=1.0) for _ in range(5)]
    user_b = fair.tag("queue:fast", organization_id=900003, user_key="user:11", cost=1.0)
    suite.check("inside one organisation, a quiet user is tagged ahead of a busy colleague",
                user_b.user_tag <= sorted(t.user_tag for t in user_a)[1])
    heavy_weight = [fair.tag("queue:ai", organization_id=900004, user_key="u", cost=1.0, weight=4.0) for _ in range(4)]
    light_weight = [fair.tag("queue:ai", organization_id=900005, user_key="u", cost=1.0, weight=1.0) for _ in range(4)]
    suite.check("a larger plan weight earns a larger share, not all of it",
                heavy_weight[-1].org_tag < light_weight[-1].org_tag and light_weight[0].org_tag <= heavy_weight[-1].org_tag)
    settle_queued(*flood, lone)

    gate = ModelGate(1)
    served: list[str] = []
    release = threading.Event()

    def holder():
        with gate.acquire(0, label="holder"):
            release.wait(5)

    def caller(label: str, org: int, rank: int = 0):
        tags = fair.tag("gate", organization_id=org, user_key=f"user:{org}", cost=1.0)
        with gate.acquire(0, label=label, rank=rank, fair_tags=(tags.org_tag, tags.user_tag), organization_id=org):
            fair.served("gate", tags, organization_id=org)
            served.append(label)

    t_hold = in_thread(holder)
    suite.wait_until(lambda: gate.stats()["active"], 2)
    callers = [in_thread(caller, f"A{i}", 910001) for i in range(5)]
    suite.wait_until(lambda: gate.stats()["waiting"]["user"] == 5, 3)
    callers.append(in_thread(caller, "B0", 910002))
    suite.wait_until(lambda: gate.stats()["waiting"]["user"] == 6, 3)
    release.set()
    for t in callers:
        t.join(10)
    suite.check("at the model gate, the other organisation's request is not served last",
                served.index("B0") <= 2, served)
    gate2 = ModelGate(1)
    served2: list[str] = []
    release2 = threading.Event()

    def hold2():
        with gate2.acquire(0, label="hold"):
            release2.wait(5)

    def ranked(label: str, rank: int):
        with gate2.acquire(0, label=label, rank=rank):
            served2.append(label)

    in_thread(hold2)
    suite.wait_until(lambda: gate2.stats()["active"], 2)
    normals = [in_thread(ranked, f"N{i}", 1) for i in range(3)]
    suite.wait_until(lambda: gate2.stats()["waiting"]["user"] == 3, 3)
    urgent = in_thread(ranked, "U", 0)
    suite.wait_until(lambda: gate2.stats()["waiting"]["user"] == 4, 3)
    release2.set()
    for t in normals + [urgent]:
        t.join(10)
    suite.check("within P0, an URGENT request (rank 0) goes before NORMAL ones that arrived first",
                served2[0] == "U", served2)
    set_fair_share(real_fair)

    # ------------------------------------------------------------------
    suite.section("[4] Priority is computed by the platform")
    op = registry.get("system.attached")
    with db_cursor() as cur:
        decision = priority.compute(cur, tenant, op, {"priority": "urgent", "urgent": True})
    suite.check("a client asking for urgency gets its operation's class", decision.priority_class is PriorityClass.NORMAL,
                decision.as_dict())
    matter = fetch_one("SELECT id FROM workspace_matters WHERE organization_id = %s ORDER BY id LIMIT 1", [suite.org])
    if matter:
        rows = execute(
            "INSERT INTO workspace_events (organization_id, matter_id, created_by_user_id, title, event_type, status, starts_at) "
            "VALUES (%s, %s, %s, 'Orchestration check hearing', 'hearing', 'scheduled', %s) RETURNING id",
            [suite.org, matter["id"], tenant.user_id, datetime.now(timezone.utc) + timedelta(hours=20)],
        )
        created_event_id = rows[0]["id"]
        cache.invalidate("")
        with db_cursor() as cur:
            urgent_decision = priority.compute(cur, replace(tenant, matter_id=matter["id"]), op, {})
        suite.check("a hearing on the matter within 48 hours makes it URGENT, ranked ahead of NORMAL",
                    urgent_decision.priority_class is PriorityClass.URGENT and urgent_decision.gate_rank == 0,
                    urgent_decision.as_dict())
        execute("DELETE FROM workspace_events WHERE id = %s", [created_event_id])
        created_event_id = None
    else:
        suite.check("a matter exists to test calendar-derived urgency", False, "no workspace_matters row")

    original_threshold = settings.orchestration_abuse_threshold
    settings.orchestration_abuse_threshold = 3
    spam = [rm.submit("system.fast", {"spam": i}, tenant, start=False) for i in range(3)]
    with db_cursor() as cur:
        demoted = priority.compute(cur, tenant, op, {})
    settings.orchestration_abuse_threshold = original_threshold
    suite.check("an abusive volume demotes the user's next request one class — it is not refused",
                demoted.priority_class is PriorityClass.BACKGROUND and any("demoted" in r for r in demoted.reasons),
                demoted.as_dict())
    settle_queued(*spam)

    # ------------------------------------------------------------------
    suite.section("[5] SLO-aware admission and backpressure")
    original_estimate = admission.estimate_wait
    admission.estimate_wait = lambda cur, op, gate_priority: 900.0
    err = refuse(rm.submit, "system.attached", {"tokens": 1}, tenant)
    admission.estimate_wait = original_estimate
    suite.check("attached work that would wait past its SLO ceiling is refused with 503 + Retry-After",
                err is not None and err.code == "admission_rejected" and rm.error_response(err).status_code == 503
                and rm.error_response(err).headers.get("retry-after"), err.as_dict() if err else None)
    suite.check("that refusal is audited", fetch_one(
        "SELECT count(*) AS n FROM audit_events WHERE event_type = 'ADMISSION_REJECTED' AND id > %s",
        [suite.marks["audit_events"]])["n"] >= 1)

    original_soft = settings.orchestration_queue_soft_limit
    settings.orchestration_queue_soft_limit = 1
    filler = rm.submit("system.fast", {"filler": True}, tenant, start=False)
    throttled = rm.submit("system.fast", {"throttled": True}, tenant, start=False)
    settings.orchestration_queue_soft_limit = original_soft
    visible_at = fetch_one("SELECT available_at > NOW() + INTERVAL '2 seconds' AS later FROM orch_outbox WHERE job_id = %s",
                           [throttled.job["id"]])
    suite.check("background work past the soft queue limit is admitted into a slower lane, not refused",
                throttled.admission.get("lane") == "throttled" and visible_at["later"], throttled.admission)
    settle_queued(filler, throttled)

    registry.register(registry.Operation(
        name="system.bulk_probe", feature="system", queue_class=QueueClass.FAST, mode=ExecutionMode.DETACHED,
        slo_class=SLOClass.BULK, priority_class=PriorityClass.BULK, executor=registry.get("system.fast").executor))
    original_hard = settings.orchestration_queue_hard_limit
    settings.orchestration_queue_hard_limit = 0
    err = refuse(rm.submit, "system.bulk_probe", {}, tenant, start=False)
    settings.orchestration_queue_hard_limit = original_hard
    suite.check("bulk work past the hard queue limit is refused", err is not None and err.code == "admission_rejected")

    import Backend.db as db_module

    original_pool = db_module.pool_stats
    db_module.pool_stats = lambda: {"in_use": 9, "max": 10, "idle": 0}
    err = refuse(rm.submit, "system.attached", {"tokens": 1}, tenant)
    db_module.pool_stats = original_pool
    suite.check("new attached AI work is refused before the connection pool is exhausted",
                err is not None and err.data.get("reason") == "database_connection_headroom")

    registry.register(registry.Operation(
        name="system.needs_ollama", feature="system", queue_class=QueueClass.AI, mode=ExecutionMode.ATTACHED,
        slo_class=SLOClass.ATTACHED_AI, hard_requires=("ollama",), executor=registry.get("system.fast").executor))
    health = get_health()
    previous = health.state("ollama")
    health.set("ollama", DependencyState.UNAVAILABLE, "admission check", breaker="closed")
    err = refuse(rm.submit, "system.needs_ollama", {}, tenant)
    health.set("ollama", previous, "restored by admission check")
    suite.check("work whose hard dependency is down is refused before it queues, with a readable reason",
                err is not None and err.code == "dependency_unavailable" and "model" in err.detail.lower(),
                err.detail if err else None)

    # ------------------------------------------------------------------
    suite.section("[6] Resource feasibility and model routing")
    manager = ResourceManager()
    manager.slots["ocr"].capacity = 0
    err = refuse(manager.feasible, ResourceProfile(ocr_slots=1))
    suite.check("work needing OCR on a deployment without it is refused honestly", err is not None and "ocr" in err.detail.lower())
    err = refuse(manager.feasible, ResourceProfile(vram_gb=manager.vram_gb + 4))
    suite.check("work needing more GPU memory than exists is refused", err is not None and err.data.get("resource") == "vram")
    suite.check("heavy database slots bound concurrent heavy work", manager.slots["heavy_db"].capacity >= 1)

    original_models = settings.llm_local_models
    primary = settings.ollama_model
    settings.llm_local_models = f"{primary},orch-check-second:3b,orch-check-huge:32b"
    targets = manager.model_targets(tenant, ResourceProfile())
    names = [t.model for t in targets]
    suite.check("the ladder lists the primary first, then the optional second model",
                names[:2] == [primary, "orch-check-second:3b"] and int(targets[0].level) == 1 and int(targets[1].level) == 2, names)
    suite.check("a model that cannot fit in this GPU is never routed to", "orch-check-huge:32b" not in names)
    health.set(f"model:{primary}", DependencyState.UNAVAILABLE, "admission check")
    rerouted = [t.model for t in manager.model_targets(tenant, ResourceProfile())]
    health.set(f"model:{primary}", DependencyState.AVAILABLE, "restored by admission check")
    suite.check("with the primary unhealthy, the second local model is first", rerouted[:1] == ["orch-check-second:3b"], rerouted)
    settings.llm_local_models = original_models
    solo = [t.model for t in manager.model_targets(tenant, ResourceProfile())]
    suite.check("with one configured model the ladder is just that model — no second model assumed",
                solo == [primary], solo)
    suite.check("no external provider appears for an organisation that has not authorized one",
                all(t.provider == "ollama" for t in manager.model_targets(tenant, ResourceProfile())))

except Exception as exc:  # noqa: BLE001
    import traceback

    traceback.print_exc()
    suite.check("suite ran to completion", False, f"{type(exc).__name__}: {exc}")
finally:
    try:
        with db_cursor(commit=True) as cur:
            cur.execute("DELETE FROM quota_limits WHERE plan_type = %s", [PLAN])
            cur.execute("DELETE FROM rate_buckets WHERE bucket_key LIKE %s OR bucket_key LIKE %s",
                        [f"rpm:user:{suite.tenant.user_id}", "tpm:%orch%"])
            if created_event_id:
                cur.execute("DELETE FROM workspace_events WHERE id = %s", [created_event_id])
            cur.execute("DELETE FROM dependency_health_events WHERE id > %s AND detail LIKE %s",
                        [suite.marks["dependency_health_events"], "%admission check%"])
        cache.invalidate("")
        get_queue().clear()
    except Exception as exc:  # noqa: BLE001
        print("cleanup extra failed:", exc)
    suite.finish()
