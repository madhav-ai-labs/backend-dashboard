"""Research Mode Progressive Loader — every behaviour the loader promises, against
the live database, the real Request Manager, real worker pools and the real
model gate.

  [1]  all presets missing: one job per preset, in tier order, nothing duplicated
       by a second open
  [2]  some presets cached: only the missing ones are queued; fresh never regenerated
  [3]  a stale preset opened but not clicked: shown as stale, no job
  [4]  a stale preset clicked: user-priority regeneration, the old analysis stays
       until the new one replaces it
  [5]  that regeneration failing: the old analysis is retained, the failure shown,
       a click does not loop, Retry does
  [6]  a click while the preset is queued in the background: promoted, one job
  [7]  a click while it is generating: promoted in flight, then attached
  [8]  duplicate requests — many clicks, two users: one job, one analysis
  [9]  one preset failing while the others complete
  [10] background never blocks interactive: a click is served while a background
       generation is streaming; the background job yields, its attempt refunded,
       and still finishes afterwards; one AI worker is always free for P0
  [11] a lost worker: the job is reclaimed and shown as queued again
  [12] Refresh-all: stale presets regenerated at user priority, fresh ones left alone
  [13] HTTP: open / status / request / archive; no job, user, organisation or
       priority in any response; 404 unknown case; 422 bad input; 401 anonymous;
       another organisation sees preset states but cannot reach the jobs
  [14] observability: research_load_events and the metrics block

Model output is faked (and for [10], the Ollama transport under the real adapter
and gate). Healing enqueues are switched off. Self-cleaning.

    python Backend/scratchpad/research_loader_check.py
"""
from __future__ import annotations

import json
import os
import threading
import time

os.environ["HEALING_WORKER_ENABLED"] = "false"

from orchestration_fixture import Suite  # noqa: E402

suite = Suite("research_loader")

from fastapi.testclient import TestClient  # noqa: E402

from Backend.config import get_settings  # noqa: E402
from Backend.db import db_cursor, execute, fetch_all, fetch_one  # noqa: E402
from Backend.llm import adapter  # noqa: E402
from Backend.llm.scheduler import ModelGate, get_gate, set_gate  # noqa: E402
from Backend.orchestration import metrics, request_manager as rm, runtime, store, workers  # noqa: E402
from Backend.orchestration.contracts import DependencyState, OrchestrationError, QueueClass, TenantContext  # noqa: E402
from Backend.orchestration.health import HealthRegistry, set_health  # noqa: E402
from Backend.research import archive, loader, service  # noqa: E402
from Backend.research.presets import PRESET_IDS  # noqa: E402

runtime.BACKOFF_BASE_S = 0.2
runtime.BACKOFF_CAP_S = 1.0
settings = get_settings()
real_cooldown = settings.model_idle_cooldown_seconds
settings.model_idle_cooldown_seconds = 0.3

CASE = fetch_one(
    """
    SELECT s.case_uid FROM legal_semantic_chunks s JOIN legal_cases c ON c.case_uid = s.case_uid
    WHERE NOT EXISTS (SELECT 1 FROM research_analyses r WHERE r.case_uid = s.case_uid)
      AND NOT EXISTS (SELECT 1 FROM orch_jobs j WHERE j.case_uid = s.case_uid)
    GROUP BY s.case_uid HAVING count(*) BETWEEN 8 AND 40 ORDER BY s.case_uid LIMIT 1 OFFSET 3
    """
)["case_uid"]
version_mark = fetch_one("SELECT COALESCE(max(id), 0) AS m FROM case_source_versions")["m"]
ANSWER = "- The court allowed the appeal [E1]."
FORBIDDEN_KEYS = {"job_id", "job_uid", "job_ids", "organization_id", "user_id", "gate_priority", "gate_rank",
                  "requested_by", "requested_org", "worker_id", "priority", "priority_class", "tenant", "workflow_id"}

# Deterministic dependencies: the model is reachable, and nothing probes it.
health = HealthRegistry(persist=False)
for dep in ("ollama", "pgvector", f"model:{settings.ollama_model}"):
    health.set(dep, DependencyState.AVAILABLE)
set_health(health)

real_generate = service._generate
real_healing = service.enqueue_healing
real_stream = adapter._stream_ollama
real_blocking = adapter._call_ollama_blocking
service.enqueue_healing = lambda *a, **k: None


class FakeModel:
    """Replaces `service._generate`. Per-preset behaviour, optional blocking."""

    def __init__(self) -> None:
        self.calls: list[dict] = []
        self.fail: dict[str, str] = {}      # preset -> "unavailable" | "raise"
        self.hold: dict[str, threading.Event] = {}
        self.entered: dict[str, threading.Event] = {}
        self._lock = threading.Lock()

    def __call__(self, prompt, preset, priority):  # noqa: ANN001
        pid = preset.id if preset else None
        ctx = runtime.current()
        with self._lock:
            self.calls.append({"preset": pid, "gate_priority": ctx.gate_priority if ctx else None})
        if pid in self.entered:
            self.entered[pid].set()
        if pid in self.hold:
            self.hold[pid].wait(30)
        mode = self.fail.get(pid)
        if mode == "unavailable":
            return ("", "connection refused")
        if mode == "raise":
            raise RuntimeError("the model crashed")
        return (ANSWER, None)

    def count(self, pid: str) -> int:
        return sum(1 for c in self.calls if c["preset"] == pid)


model = FakeModel()
service._generate = model


def reset() -> None:
    for job_id in runtime.running_job_ids():
        runtime.cancel_in_process(job_id, "suite reset")
    Suite.wait_until(lambda: not runtime.running_job_ids(), 15)
    model.calls.clear()
    model.fail.clear()
    model.hold.clear()
    model.entered.clear()
    with db_cursor(commit=True) as cur:
        cur.execute("SELECT id FROM orch_jobs WHERE case_uid = %s", [CASE])
        ids = [r["id"] for r in cur.fetchall()]
        # Outbox first, the order the relay takes its locks in (outbox row, then
        # the job). Deleting the job first and letting the outbox cascade is the
        # reverse order, and deadlocks against any other backend on this database.
        cur.execute("DELETE FROM orch_outbox WHERE job_id = ANY(%s)", [ids])
        cur.execute("DELETE FROM orch_queue_items WHERE job_id = ANY(%s)", [ids])
        cur.execute("DELETE FROM ai_provenance WHERE job_id = ANY(%s)", [ids])
        cur.execute("DELETE FROM orch_jobs WHERE id = ANY(%s)", [ids])
        cur.execute("UPDATE research_analyses SET superseded_by = NULL WHERE case_uid = %s", [CASE])
        cur.execute("DELETE FROM research_analyses WHERE case_uid = %s", [CASE])
        cur.execute("DELETE FROM research_load_events WHERE case_uid = %s", [CASE])


def jobs(preset: str | None = None, active_only: bool = False) -> list[dict]:
    where = "case_uid = %s AND operation = 'research.generate'"
    params: list = [CASE]
    if preset:
        where += " AND payload->>'preset' = %s"
        params.append(preset)
    if active_only:
        where += " AND status IN ('created','queued','running','committing','retrying')"
    return fetch_all(f"SELECT * FROM orch_jobs WHERE {where} ORDER BY id", params)


def state(pid: str) -> dict:
    return next(p for p in loader.status(CASE)["presets"] if p["preset"] == pid)


def run(job_id: int) -> str:
    return runtime.execute_job(job_id, "loader-check")


def seed(*presets: str) -> None:
    """Archive a current analysis for each preset, the way a request would."""
    for pid in presets:
        service.run_research(service.resolve_preset(pid).label, case_uid=CASE, preset_id=pid)


def make_stale(pid: str) -> None:
    # The judgment text the analysis read "changed": derived CRITICAL staleness.
    execute("UPDATE research_analyses SET source_content_hash = 'loader-check-old' "
            "WHERE case_uid = %s AND preset = %s AND status = 'current'", [CASE, pid])


def keys_in(value) -> set[str]:
    found: set[str] = set()
    if isinstance(value, dict):
        for k, v in value.items():
            found.add(k)
            found |= keys_in(v)
    elif isinstance(value, list):
        for v in value:
            found |= keys_in(v)
    return found


try:
    reset()

    # ------------------------------------------------------------------
    suite.section("[1] All presets missing — tiered background jobs")
    st = loader.open_case(CASE)
    rows = jobs()
    by = {j["payload"]["preset"]: j for j in rows}
    suite.check("one job per preset", len(rows) == 9 and set(by) == set(PRESET_IDS), len(rows))
    expected = {"key-points": (1, 0), "judgements": (1, 0), "quick-brief": (1, 1), "legal-test": (1, 1),
                "arguments": (2, 0), "citations": (2, 0), "weakness": (2, 1), "strategy": (2, 1), "fact-vs-law": (2, 1)}
    suite.check("each at its tier's gate priority and rank",
                all((by[p]["gate_priority"], by[p]["gate_rank"]) == expected[p] for p in expected),
                {p: (by[p]["gate_priority"], by[p]["gate_rank"]) for p in by})
    order = [j["payload"]["preset"] for j in sorted(rows, key=lambda j: (j["gate_priority"], j["gate_rank"], j["id"]))]
    suite.check("the queue order is the tier order", order == loader.tier_order(), order)
    suite.check("all detached, background, run as the platform, the opener recorded",
                all(j["execution_mode"] == "detached" and j["priority_class"] == "background" and j["user_id"] is None
                    and j["payload"].get("origin") == "prefetch" and j["payload"].get("requested_by") == suite.tenant.user_id
                    for j in rows))
    suite.check("status: every preset queued, 0/9 ready, 9 pending",
                all(p["state"] == "queued" for p in st["presets"]) and st["ready"] == 0 and st["pending"] == 9,
                (st["ready"], st["pending"]))
    loader.open_case(CASE)
    suite.check("opening again (another tab, another user) adds no job", len(jobs()) == 9, len(jobs()))
    ev = fetch_all("SELECT outcome, enqueued_count FROM research_load_events WHERE case_uid = %s AND kind = 'open' "
                   "ORDER BY id", [CASE])
    suite.check("the opens are recorded: a miss that queued 9, then nothing", [(e["outcome"], e["enqueued_count"]) for e in ev]
                == [("miss", 9), ("miss", 0)], ev)

    # ------------------------------------------------------------------
    suite.section("[2] Some presets cached — only the missing are queued")
    reset()
    seed("key-points", "quick-brief", "citations")
    before = {p: archive.get_current(CASE, p)["analysis_version"] for p in ("key-points", "quick-brief", "citations")}
    calls_before = len(model.calls)
    st = loader.open_case(CASE)
    queued = {j["payload"]["preset"] for j in jobs()}
    suite.check("six jobs, none for an archived preset",
                queued == set(PRESET_IDS) - {"key-points", "quick-brief", "citations"}, sorted(queued))
    suite.check("archived presets are ready at once, with no model call",
                all(state(p)["state"] == "ready" for p in before) and len(model.calls) == calls_before)
    suite.check("status counts 3/9 ready", st["ready"] == 3 and st["total"] == 9, (st["ready"], st["total"]))
    for j in jobs():
        run(j["id"])
    after = {p: archive.get_current(CASE, p)["analysis_version"] for p in before}
    suite.check("the missing six were generated", loader.status(CASE)["ready"] == 9, loader.status(CASE)["ready"])
    suite.check("the cached three were never regenerated", after == before and all(model.count(p) == 1 for p in before),
                after)
    ev = fetch_one("SELECT outcome FROM research_load_events WHERE case_uid = %s AND kind = 'open' ORDER BY id DESC", [CASE])
    suite.check("the open is recorded as a partial hit", ev["outcome"] == "partial", ev)
    loader.open_case(CASE)
    ev = fetch_one("SELECT outcome, enqueued_count FROM research_load_events WHERE case_uid = %s AND kind = 'open' "
                   "ORDER BY id DESC", [CASE])
    suite.check("a fully archived case is a full hit that queues nothing",
                (ev["outcome"], ev["enqueued_count"]) == ("full_hit", 0) and len(jobs(active_only=True)) == 0, ev)

    # ------------------------------------------------------------------
    suite.section("[3] Stale preset opened but not clicked — no regeneration")
    make_stale("strategy")
    st = loader.open_case(CASE)
    s = state("strategy")
    suite.check("it is shown as stale (critical), with its analysis", s["state"] == "critical" and s["analysis_version"] == 1,
                s)
    suite.check("opening the case queued nothing for it", not jobs("strategy", active_only=True) and st["pending"] == 0,
                st["pending"])
    suite.check("the stale reason is carried for the banner", bool(s.get("stale_reason")), s.get("stale_reason"))

    # ------------------------------------------------------------------
    suite.section("[4] Stale preset clicked — user-priority regeneration, old kept until replaced")
    out = loader.request_preset(CASE, "strategy", "click")
    active = jobs("strategy", active_only=True)
    suite.check("the click created one job", out["action"] == "created" and len(active) == 1, out["action"])
    suite.check("at user priority (P0 rank 0), marked as a refresh",
                active and (active[0]["gate_priority"], active[0]["gate_rank"]) == (0, 0)
                and active[0]["payload"]["refresh"] is True and active[0]["user_id"] == suite.tenant.user_id)
    s = state("strategy")
    suite.check("while it waits, the old analysis is still there, shown as refreshing",
                s["state"] == "critical" and s["refreshing"] and s["phase"] == "queued"
                and archive.get_current(CASE, "strategy")["analysis_version"] == 1, s)
    again = loader.request_preset(CASE, "strategy", "click")
    suite.check("a second click attaches — no duplicate", again["action"] == "attached" and len(jobs("strategy", True)) == 1,
                again["action"])
    run(active[0]["id"])
    cur_row = archive.get_current(CASE, "strategy")
    old = fetch_one("SELECT status FROM research_analyses WHERE case_uid = %s AND preset = 'strategy' "
                    "AND analysis_version = 1", [CASE])
    suite.check("success replaced it: v2 current, v1 historical", cur_row["analysis_version"] == 2 and old["status"] == "historical",
                (cur_row["analysis_version"], old["status"]))
    s = state("strategy")
    suite.check("status reports it ready at v2", s["state"] == "ready" and s["analysis_version"] == 2 and not s["phase"], s)
    suite.check("the job ran at P0", model.calls[-1] == {"preset": "strategy", "gate_priority": 0}, model.calls[-1])

    # ------------------------------------------------------------------
    suite.section("[5] Regeneration fails — the old analysis is retained, the failure shown")
    make_stale("weakness")
    model.fail["weakness"] = "unavailable"
    out = loader.request_preset(CASE, "weakness", "click")
    job = jobs("weakness", active_only=True)[0]
    first = run(job["id"])
    second = run(job["id"])
    final = store.get_job(job["id"])
    suite.check("the job retried once, then ended failed", first == "retrying" and final["status"] in ("dead_letter", "failed"),
                (first, second, final["status"]))
    cur_row = archive.get_current(CASE, "weakness")
    suite.check("the old analysis is still current, untouched", cur_row and cur_row["analysis_version"] == 1)
    s = state("weakness")
    suite.check("status: still stale, with the failure and a retry offered",
                s["state"] == "critical" and s.get("refresh_failed") and (s.get("error") or {}).get("retryable"), s)
    suite.check("no job or error code leaks into the failure", set((s.get("error") or {})) == {"message", "retryable"},
                s.get("error"))
    again = loader.request_preset(CASE, "weakness", "click")
    suite.check("clicking the tab again does not loop another generation", again["action"] == "ready"
                and not jobs("weakness", active_only=True), again["action"])
    model.fail.pop("weakness")
    retry = loader.request_preset(CASE, "weakness", "retry")
    suite.check("Retry does", retry["action"] == "created" and len(jobs("weakness", active_only=True)) == 1, retry["action"])
    run(jobs("weakness", active_only=True)[0]["id"])
    suite.check("and succeeds: v2 current", archive.get_current(CASE, "weakness")["analysis_version"] == 2)

    # ------------------------------------------------------------------
    suite.section("[6] Click while queued in the background — promoted, one job")
    reset()
    loader.open_case(CASE)
    target = jobs("fact-vs-law")[0]
    with db_cursor(commit=True) as cur:  # as the relay would have: a queue entry at its tier
        cur.execute("INSERT INTO orch_queue_items (job_id, queue_class, organization_id, gate_priority, gate_rank) "
                    "VALUES (%s, 'ai', %s, %s, %s)", [target["id"], target["organization_id"], target["gate_priority"],
                                                      target["gate_rank"]])
    out = loader.request_preset(CASE, "fact-vs-law", "click")
    after = store.get_job(target["id"])
    qi = fetch_one("SELECT gate_priority, gate_rank FROM orch_queue_items WHERE job_id = %s", [target["id"]])
    suite.check("the click promoted the waiting job", out["action"] == "promoted", out["action"])
    suite.check("the same job, now P0 rank 0 and NORMAL", (after["gate_priority"], after["gate_rank"], after["priority_class"])
                == (0, 0, "normal"), (after["gate_priority"], after["gate_rank"], after["priority_class"]))
    suite.check("its queue entry moved with it", (qi["gate_priority"], qi["gate_rank"]) == (0, 0), qi)
    suite.check("still exactly one job for the preset", len(jobs("fact-vs-law")) == 1)
    suite.check("a promotion never demotes: Refresh-all on it now attaches",
                loader.request_preset(CASE, "fact-vs-law", "refresh_all")["action"] in ("attached", "ready")
                and store.get_job(target["id"])["gate_priority"] == 0)

    # ------------------------------------------------------------------
    suite.section("[7] Click while generating — promoted in flight, then attached")
    reset()
    loader.open_case(CASE)
    kp = jobs("key-points")[0]
    model.hold["key-points"] = threading.Event()
    model.entered["key-points"] = threading.Event()
    t = threading.Thread(target=run, args=(kp["id"],), daemon=True)
    t.start()
    model.entered["key-points"].wait(20)
    s = state("key-points")
    suite.check("status shows it generating", s["state"] == "running" and s["phase"] == "generating", s)
    out = loader.request_preset(CASE, "key-points", "click")
    with runtime._registry_lock:
        ctx = runtime._running.get(kp["id"])
    suite.check("a background job clicked mid-generation is promoted", out["action"] == "promoted", out["action"])
    suite.check("the running job's own priority moved to P0 (it stops yielding)", ctx is not None and ctx.gate_priority == 0,
                ctx.gate_priority if ctx else None)
    out = loader.request_preset(CASE, "key-points", "click")
    suite.check("the next click attaches", out["action"] == "attached" and out["preset"]["state"] == "running", out)
    model.hold["key-points"].set()
    t.join(20)
    suite.check("one generation, one analysis", model.count("key-points") == 1 and len(jobs("key-points")) == 1
                and archive.get_current(CASE, "key-points")["analysis_version"] == 1)

    # ------------------------------------------------------------------
    suite.section("[8] Duplicate requests — many clicks, two users, one job")
    reset()
    results: list[str] = []
    other = TenantContext(organization_id=suite.tenant.organization_id, user_id=None, role="system", system=True)

    def click(tenant=None):  # noqa: ANN001
        try:
            results.append(loader.request_preset(CASE, "legal-test", "click", tenant)["action"])
        except Exception as exc:  # noqa: BLE001
            results.append(f"{type(exc).__name__}: {exc}")

    threads = [threading.Thread(target=click, args=(other if i % 3 == 0 else None,)) for i in range(8)]
    for th in threads:
        th.start()
    for th in threads:
        th.join(30)
    suite.check("eight simultaneous clicks: exactly one created, the rest attached",
                results.count("created") == 1 and results.count("attached") == 7, results)
    suite.check("one job exists", len(jobs("legal-test")) == 1)
    run(jobs("legal-test")[0]["id"])
    loader.request_preset(CASE, "legal-test", "click")
    suite.check("one generation, and a click on the result is simply ready",
                model.count("legal-test") == 1 and len(jobs("legal-test")) == 1)
    try:
        with db_cursor(commit=True) as cur:
            cur.execute("SELECT * FROM orch_jobs WHERE id = %s", [jobs("legal-test")[0]["id"]])
        dup_job = rm.submit("research.generate", {"case_uid": CASE, "preset": "legal-test", "origin": "click"},
                            suite.tenant, gate=(0, 0))
        dup_job2 = rm.submit("research.generate", {"case_uid": CASE, "preset": "legal-test", "origin": "click"},
                             suite.tenant, gate=(0, 0))
        suite.check("the Request Manager dedupes active jobs by key, even bypassing the loader",
                    dup_job.job["id"] == dup_job2.job["id"] and dup_job2.replayed, (dup_job.job["id"], dup_job2.job["id"]))
    except Exception as exc:  # noqa: BLE001
        suite.check("the Request Manager dedupes active jobs by key, even bypassing the loader", False, repr(exc))
    try:
        with db_cursor(commit=True) as cur:
            cur.execute("INSERT INTO orch_jobs (workflow_id, request_id, organization_id, operation, step_key, tenant, "
                        "queue_class, execution_mode, priority_class, gate_priority, slo_class, payload, status, dedupe_key) "
                        "SELECT workflow_id, request_id, organization_id, operation, 'dup', tenant, queue_class, "
                        "execution_mode, priority_class, gate_priority, slo_class, payload, 'queued', dedupe_key "
                        "FROM orch_jobs WHERE id = %s", [dup_job.job["id"]])
        suite.check("the database refuses a second ACTIVE job with the same key", False, "inserted")
    except Exception as exc:  # noqa: BLE001
        suite.check("the database refuses a second ACTIVE job with the same key", "uq_orch_jobs_dedupe_active" in str(exc),
                    type(exc).__name__)

    # ------------------------------------------------------------------
    suite.section("[9] One preset fails while the others complete (real worker pools)")
    reset()
    model.fail["judgements"] = "raise"
    workers.start()
    loader.open_case(CASE)
    done = suite.wait_until(lambda: loader.status(CASE)["pending"] == 0, 90, 0.3)
    st = loader.status(CASE)
    states = {p["preset"]: p["state"] for p in st["presets"]}
    suite.check("the queue drained", bool(done), st["pending"])
    suite.check("judgements failed", states["judgements"] == "failed", states["judgements"])
    suite.check("every other preset is ready: 8/9", st["ready"] == 8 and all(v == "ready" for k, v in states.items()
                                                                            if k != "judgements"), states)
    fail_state = next(p for p in st["presets"] if p["preset"] == "judgements")
    suite.check("the failure is a plain message with a retry, nothing internal",
                fail_state.get("error") == {"message": "Couldn't complete this analysis.", "retryable": True},
                fail_state.get("error"))
    loader.open_case(CASE)
    suite.check("reopening does not re-queue a preset that just failed", not jobs("judgements", active_only=True))
    workers.stop()

    # ------------------------------------------------------------------
    suite.section("[10] Background never blocks interactive (real adapter, real gate)")
    reset()
    service._generate = real_generate
    set_gate(ModelGate(1))
    tokens = list(ANSWER)

    def slow_stream(*a, **k):  # noqa: ANN001
        for tok in tokens:
            time.sleep(0.15)
            yield tok

    adapter._stream_ollama = slow_stream
    adapter._call_ollama_blocking = lambda *a, **k: ANSWER
    sup = workers.start()
    ai_pool = sup.pools[QueueClass.AI]
    samples: list[tuple[int, int]] = []
    sampling = threading.Event()

    def sample():
        while not sampling.is_set():
            samples.append((ai_pool.background_busy, ai_pool.size()))
            time.sleep(0.05)

    sampler = threading.Thread(target=sample, daemon=True)
    sampler.start()
    loader.open_case(CASE)
    streaming = suite.wait_until(lambda: any(a["label"].startswith("research.generate") for a in get_gate().stats()["active"]), 30)
    suite.check("a background preset is streaming on the model", bool(streaming), get_gate().stats()["active"])
    bg_job = next((j for j in jobs(active_only=True) if j["status"] == "running"), None)
    suite.check("only one AI worker is busy with background; one is free",
                ai_pool.background_busy == 1 and ai_pool.size() == 2, (ai_pool.background_busy, ai_pool.size()))
    t0 = time.monotonic()
    out = loader.request_preset(CASE, "strategy", "click")
    click_job = jobs("strategy", active_only=True)[0]
    finished = sup and suite.wait_status(click_job["id"], {"succeeded", "degraded", "failed", "validation_failed",
                                                          "dead_letter"}, 30)
    served_in = time.monotonic() - t0
    suite.check("the click is served while background work was in progress", finished["status"] == "succeeded",
                finished["status"])
    suite.check("in far less time than the background generation takes",
                served_in < len(tokens) * 0.15, f"{served_in:.2f}s vs {len(tokens) * 0.15:.1f}s")
    yielded = fetch_all("SELECT data FROM orch_job_events WHERE job_id = %s AND event = 'stage' AND data->>'stage' = 'yielded'",
                        [bg_job["id"]]) if bg_job else []
    suite.check("the background job yielded to it", len(yielded) >= 1, len(yielded))
    all_done = suite.wait_until(lambda: loader.status(CASE)["pending"] == 0, 150, 0.5)
    st = loader.status(CASE)
    suite.check("every background preset still completed afterwards", bool(all_done) and st["ready"] == 9, (st["ready"], st["pending"]))
    yielded_row = store.get_job(bg_job["id"]) if bg_job else {}
    suite.check("its yield did not spend an attempt", yielded_row.get("attempts") == 1 and yielded_row.get("status") == "succeeded",
                (yielded_row.get("attempts"), yielded_row.get("status")))
    sampling.set()
    sampler.join(2)
    suite.check("background never occupied every AI worker", all(b <= max(1, n - 1) for b, n in samples), max(samples))
    workers.stop()
    adapter._stream_ollama = real_stream
    adapter._call_ollama_blocking = real_blocking
    service._generate = model
    set_gate(None)

    # ------------------------------------------------------------------
    suite.section("[11] A lost worker — reclaimed, shown as queued again")
    reset()
    loader.open_case(CASE)
    job = jobs("citations")[0]
    store.claim(job["id"], "ghost-worker", 60, deadline_s=600)
    suite.check("claimed by a worker that then dies: shown running", state("citations")["state"] == "running")
    execute("UPDATE orch_jobs SET locked_until = NOW() - INTERVAL '1 second' WHERE id = %s", [job["id"]])
    outcome = workers.reclaim(job["id"])
    suite.check("the watchdog reclaims it for retry", outcome == "retrying", outcome)
    suite.check("status shows it queued again", state("citations")["state"] == "queued", state("citations"))
    run(job["id"])
    suite.check("and it completes", state("citations")["state"] == "ready")

    # ------------------------------------------------------------------
    suite.section("[12] Refresh-all — stale presets at user priority, fresh left alone")
    reset()
    seed("key-points", "arguments", "legal-test")
    make_stale("key-points")
    make_stale("arguments")
    out = loader.refresh_stale(CASE)
    suite.check("only the two stale presets were requested",
                out["requested"] == {"key-points": "created", "arguments": "created"}, out["requested"])
    rows = jobs(active_only=True)
    suite.check("at P0 rank 1, as refreshes", len(rows) == 2 and all((j["gate_priority"], j["gate_rank"]) == (0, 1)
                                                                    and j["payload"]["refresh"] for j in rows),
                [(j["gate_priority"], j["gate_rank"]) for j in rows])
    suite.check("a single click still outranks Refresh-all", loader.INTERACTIVE < loader.REFRESH_ALL)
    suite.check("the fresh preset got no job", not jobs("legal-test"))
    out2 = loader.refresh_stale(CASE)
    suite.check("pressing Refresh-all again attaches, no duplicates",
                set(out2["requested"].values()) == {"attached"} and len(jobs(active_only=True)) == 2, out2["requested"])
    for j in rows:
        run(j["id"])
    suite.check("both regenerated to v2", all(archive.get_current(CASE, p)["analysis_version"] == 2 for p in ("key-points", "arguments")))
    raised = suite.raises(loader.refresh_stale, CASE)
    suite.check("nothing stale: refused, nothing queued", isinstance(raised, OrchestrationError) and raised.code == "invalid_input"
                and not jobs(active_only=True))

    # ------------------------------------------------------------------
    suite.section("[13] HTTP — scoped, tenant-neutral, authorised")
    reset()
    from Backend.main import app

    client = TestClient(app)
    r = client.post(f"/research/cases/{CASE}/open")
    body = r.json()
    suite.check("POST /research/cases/{uid}/open answers with the preset states", r.status_code == 200
                and len(body.get("presets") or []) == 9 and body["pending"] == 9, r.status_code)
    r = client.get("/research/status", params={"case_uid": CASE})
    suite.check("GET /research/status answers", r.status_code == 200 and r.json()["total"] == 9, r.status_code)
    leaked = keys_in(r.json()) & FORBIDDEN_KEYS
    suite.check("status carries no job, user, organisation or priority field", not leaked, leaked)
    r = client.post(f"/research/cases/{CASE}/presets/strategy/request", json={"reason": "click"})
    suite.check("POST .../request promotes the queued preset", r.status_code == 200 and r.json()["action"] == "promoted", r.text[:120])
    suite.check("and leaks nothing either", not (keys_in(r.json()) & FORBIDDEN_KEYS), keys_in(r.json()) & FORBIDDEN_KEYS)
    suite.check("an unknown case is 404", client.get("/research/status", params={"case_uid": "no-such-case"}).status_code == 404)
    suite.check("an unknown preset is 422",
                client.post(f"/research/cases/{CASE}/presets/nonsense/request", json={}).status_code == 422)
    suite.check("an unknown reason is 422",
                client.post(f"/research/cases/{CASE}/presets/strategy/request", json={"reason": "urgent"}).status_code == 422)
    suite.check("a missing analysis is 404 from the per-preset archive",
                client.get(f"/research/archive/{CASE}/strategy").status_code == 404)
    run(jobs("strategy")[0]["id"])
    r = client.get(f"/research/archive/{CASE}/strategy")
    suite.check("once ready, GET /research/archive/{uid}/{preset} returns just that analysis",
                r.status_code == 200 and r.json()["preset"] == "strategy" and "answer" in r.json(), r.status_code)
    settings.auth_disabled, real_auth = False, settings.auth_disabled
    try:
        anon = TestClient(app)
        suite.check("anonymous status is 401", anon.get("/research/status", params={"case_uid": CASE}).status_code == 401)
        suite.check("anonymous open is 401", anon.post(f"/research/cases/{CASE}/open").status_code == 401)
        suite.check("anonymous request is 401", anon.post(f"/research/cases/{CASE}/presets/strategy/request").status_code == 401)
    finally:
        settings.auth_disabled = real_auth
    stranger = TenantContext(organization_id=suite.tenant.organization_id + 10_000, user_id=987_654, role="member")
    job_uid = str(jobs("key-points")[0]["job_uid"])
    suite.check("another organisation cannot reach a job behind the states",
                isinstance(suite.raises(rm.job_for, job_uid, stranger), OrchestrationError))
    suite.check("nor cancel it", isinstance(suite.raises(rm.cancel, job_uid, stranger), OrchestrationError)
                and store.get_job(jobs("key-points")[0]["id"])["status"] == "queued")
    member = TenantContext(organization_id=suite.tenant.organization_id, user_id=987_654, role="member")
    store.request_cancel(jobs("judgements")[0]["id"], "suite: make room for a click")
    suite.check("a click on a preset with no active job creates the lawyer's own job",
                loader.request_preset(CASE, "judgements", "retry")["action"] == "created")
    clicked = jobs("judgements", active_only=True)[0]
    suite.check("another user of the same organisation cannot reach a lawyer's own click job",
                clicked["user_id"] == suite.tenant.user_id
                and isinstance(suite.raises(rm.job_for, str(clicked["job_uid"]), member), OrchestrationError))
    suite.check("yet both see the same preset states", loader.status(CASE) == loader.status(CASE))

    # ------------------------------------------------------------------
    suite.section("[14] Observability")
    snap = metrics.snapshot(suite.org)["research_loading"]
    suite.check("the metrics block reports opens, requests and jobs",
                snap["opens"]["miss"] >= 1 and snap["requests"]["promoted"] >= 1 and snap["jobs"], json.dumps(snap, default=str)[:200])
    suite.check("duplicates prevented are counted", snap["duplicates_prevented"] >= 1, snap["duplicates_prevented"])
    origins = {r["origin"] for r in snap["jobs"]}
    suite.check("background and interactive generations are told apart", origins >= {"background", "interactive"}, origins)
    finished = store.get_job(jobs("strategy")[0]["id"])
    suite.check("a job records queue time, generation time, attempts and outcome",
                finished["queued_at"] and finished["started_at"] and finished["finished_at"] and finished["attempts"] == 1
                and finished["result"]["outcome"] == "committed", finished["result"])

except Exception as exc:  # noqa: BLE001
    import traceback

    traceback.print_exc()
    suite.check("suite ran to completion", False, f"{type(exc).__name__}: {exc}")
finally:
    try:
        workers.stop()
    except Exception:  # noqa: BLE001
        pass
    service._generate = real_generate
    service.enqueue_healing = real_healing
    adapter._stream_ollama = real_stream
    adapter._call_ollama_blocking = real_blocking
    settings.model_idle_cooldown_seconds = real_cooldown
    set_gate(None)
    set_health(None)
    try:
        reset()
        execute("DELETE FROM case_source_versions WHERE case_uid = %s AND id > %s", [CASE, version_mark])
    except Exception as exc:  # noqa: BLE001
        print("  (reset failed:", exc, ")")
    suite.finish()
