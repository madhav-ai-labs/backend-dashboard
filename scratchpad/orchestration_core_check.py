"""Orchestration core — durable jobs, the outbox, the queue, attached views, cancel, retries.

The guarantees everything else is built on:

  * submit is ONE transaction: request + workflow + job + outbox + audit, or nothing;
  * the outbox relay and the queue backend (contract checks run against whatever
    backend is configured); losing the queue state loses nothing;
  * an attached job streams through a view — and a client disconnect only closes
    the view: the job completes and commits;
  * a late view reattaches: durable milestones replayed, the text so far as one
    `partial` frame, then live tokens, with nothing duplicated or dropped;
  * an explicit cancel commits nothing, and a cancel cannot slip past the commit CAS;
  * retries back off (with jitter) for retryable failures only; the budget spent
    means dead letter; replay puts it back;
  * queue TTL expiry, execution deadlines and expired leases are handled by the
    watchdog; a job lost while committing goes to review, never retried blindly.

Uses the `system.*` diagnostic operations — no model, no corpus. Self-cleaning.

    python Backend/scratchpad/orchestration_core_check.py
"""
from __future__ import annotations

import time

from orchestration_fixture import Suite, collect, in_thread, parse

suite = Suite("core")

from Backend.db import db_cursor, execute, fetch_one  # noqa: E402
from Backend.orchestration import (  # noqa: E402
    events,
    outbox,
    recovery,
    request_manager as rm,
    runtime,
    store,
    workers,
    workflow_engine,
)
from Backend.orchestration.contracts import OrchestrationError  # noqa: E402
from Backend.orchestration.queues import QueueItem, get_queue  # noqa: E402

runtime.BACKOFF_BASE_S = 0.3   # keep retry tests quick; the formula is what is checked
runtime.BACKOFF_CAP_S = 2.0

try:
    # ------------------------------------------------------------------
    suite.section("[1] Submit is one transaction")
    handle = rm.submit("system.fast", {"result": "one"}, suite.tenant, start=False)
    job = handle.job
    counts = fetch_one(
        """
        SELECT (SELECT count(*) FROM orch_requests WHERE id = %s) AS requests,
               (SELECT count(*) FROM orch_workflows WHERE request_id = %s) AS workflows,
               (SELECT count(*) FROM orch_jobs WHERE request_id = %s) AS jobs,
               (SELECT count(*) FROM orch_outbox WHERE job_id = %s) AS outbox,
               (SELECT count(*) FROM audit_events WHERE request_id = %s AND event_type = 'REQUEST_SUBMITTED') AS audit
        """,
        [handle.request["id"]] * 3 + [job["id"], handle.request["id"]],
    )
    suite.check("request, workflow, job, outbox row and audit event all exist",
                all(counts[k] == 1 for k in counts), counts)
    suite.check("a detached root job is queued, not started", job["status"] == "queued")
    suite.check("the job carries its version snapshot and tenant",
                "pipeline_version" in (job["version_snapshot"] or {}) and job["tenant"]["organization_id"] == suite.org)

    original_create = workflow_engine.create

    def exploding_create(cur, **kw):
        original_create(cur, **kw)
        raise RuntimeError("crash after the jobs were inserted")

    workflow_engine.create = exploding_create
    before = fetch_one("SELECT count(*) AS n FROM orch_requests WHERE organization_id = %s", [suite.org])["n"]
    err = suite.raises(rm.submit, "system.fast", {"result": "never"}, suite.tenant)
    workflow_engine.create = original_create
    after = fetch_one("SELECT count(*) AS n FROM orch_requests WHERE organization_id = %s", [suite.org])["n"]
    suite.check("a crash mid-submit leaves no request, job or outbox row", err is not None and before == after,
                f"{type(err).__name__ if err else None}; requests {before} -> {after}")
    orphan_outbox = fetch_one("SELECT count(*) AS n FROM orch_outbox o LEFT JOIN orch_jobs j ON j.id = o.job_id "
                              "WHERE j.id IS NULL")["n"]
    suite.check("no outbox row points at a missing job", orphan_outbox == 0, orphan_outbox)

    # ------------------------------------------------------------------
    suite.section("[2] Outbox relay and the queue backend contract")
    backend = get_queue()
    delivered = outbox.deliver_batch()
    suite.check("the relay delivers the queued job", delivered >= 1 and backend.contains(job["id"]), delivered)
    again = outbox.deliver_batch()
    suite.check("a delivered row is not delivered twice", not fetch_one(
        "SELECT 1 AS x FROM orch_outbox WHERE job_id = %s AND delivered_at IS NULL", [job["id"]]), again)
    item = QueueItem(job["id"], "fast", suite.org, job["gate_priority"], job["gate_rank"], 0.0, 0.0)
    depth = backend.depth("fast")
    backend.push(item)
    suite.check("push is idempotent", backend.depth("fast") == depth and backend.contains(job["id"]), depth)
    popped = backend.pop("fast")
    suite.check("pop returns the item", popped is not None and popped.job_id == job["id"])
    suite.check("a popped item is gone", not backend.contains(job["id"]))

    got: list[int] = []
    backend.push(item)
    threads = [in_thread(lambda: got.append(getattr(backend.pop("fast"), "job_id", None))) for _ in range(6)]
    for t in threads:
        t.join()
    suite.check("exactly one of six concurrent poppers wins an item", [g for g in got if g] == [job["id"]], got)

    backend.push(QueueItem(job["id"], "fast", suite.org, 1, 0, 0.0, 0.0, delay_s=30))
    suite.check("a delayed item is not available yet", backend.pop("fast") is None)
    backend.remove(job["id"])
    suite.check("remove forgets an item", not backend.contains(job["id"]))

    # Ordering: priority, then rank, then organisation tag, then user tag.
    backend.clear()
    specs = [(1, 0, 5.0, 0.0), (0, 1, 0.0, 0.0), (0, 0, 9.0, 0.0), (0, 0, 1.0, 3.0), (0, 0, 1.0, 2.0)]
    ids = []
    for p, r, o, u in specs:
        probe = rm.submit("system.fast", {"order_probe": [p, r, o, u]}, suite.tenant, start=False)
        execute("UPDATE orch_outbox SET delivered_at = NOW() WHERE job_id = %s", [probe.job["id"]])
        backend.push(QueueItem(probe.job["id"], "fast", suite.org, p, r, o, u))
        ids.append(probe.job["id"])
    order = []
    while True:
        it = backend.pop("fast")
        if it is None:
            break
        order.append(ids.index(it.job_id))
    execute("UPDATE orch_jobs SET status = 'cancelled' WHERE id = ANY(%s)", [ids])
    suite.check("pop order: gate priority, rank, organisation tag, user tag", order == [4, 3, 2, 1, 0], order)

    # Queue-state loss: the backend is wiped; Postgres rebuilds it.
    lost = rm.submit("system.fast", {"result": "survives"}, suite.tenant)
    outbox.deliver_batch()
    wiped = backend.clear()
    rebuilt = recovery.rebuild_queue()
    suite.check("after the queue backend is wiped, recovery rebuilds it from Postgres",
                wiped >= 1 and rebuilt >= 1 and backend.contains(lost.job["id"]), f"wiped {wiped}, rebuilt {rebuilt}")
    backend.clear()

    # ------------------------------------------------------------------
    suite.section("[3] Attached execution streams through a view")
    h = rm.submit("system.attached", {"tokens": 12, "token_delay_s": 0.01, "result": "attached"}, suite.tenant)
    frames = [parse(f) for f in collect(rm.stream(h))]
    kinds = [e for e, _ in frames]
    suite.check("the first frame is a stage carrying the job id",
                frames[0][0] == "stage" and frames[0][1].get("job_id") == h.job_uid, frames[0])
    suite.check("every token arrives, then done", kinds.count("token") == 12 and kinds[-1] == "done", kinds[-3:])
    done = frames[-1][1]
    suite.check("the done frame carries the result", done.get("echo") == "attached" and done.get("text", "").startswith("t0 "))
    row = suite.wait_status(h.job["id"], {"succeeded"})
    suite.check("the job is SUCCEEDED in Postgres", row["status"] == "succeeded", row["status"])
    suite.check("JOB_STARTED and JOB_SUCCEEDED/AI_RESULT audit events were written", fetch_one(
        "SELECT count(*) AS n FROM audit_events WHERE job_id = %s AND event_type IN ('JOB_STARTED', 'AI_RESULT_GENERATED', 'JOB_SUCCEEDED')",
        [h.job["id"]])["n"] >= 2)

    blocking_handle, outcome = rm.run("system.attached", {"tokens": 3, "token_delay_s": 0.0, "result": "blocking"}, suite.tenant)
    suite.check("the blocking path returns the result", outcome.get("status") == "succeeded"
                and (outcome.get("result") or {}).get("echo") == "blocking", outcome.get("status"))

    # ------------------------------------------------------------------
    suite.section("[4] A client disconnect is not a cancel")
    h = rm.submit("system.attached", {"tokens": 30, "token_delay_s": 0.03, "write": True, "note": "disconnect"},
                  suite.tenant)
    view = rm.stream(h)
    first = collect(view, limit=4)
    view.close()   # the browser tab went away
    row = suite.wait_status(h.job["id"], {"succeeded", "failed", "cancelled"}, 20)
    suite.check("the view closed after a few frames", len(first) == 4)
    suite.check("the job ran on to SUCCEEDED", row["status"] == "succeeded", row["status"])
    suite.check("and committed exactly once", suite.drill_writes(h.job_uid) == 1, suite.drill_writes(h.job_uid))

    # ------------------------------------------------------------------
    suite.section("[5] Reattach: replay, then the text so far, then live")
    h = rm.submit("system.attached", {"tokens": 60, "token_delay_s": 0.03, "result": "reattach"}, suite.tenant)
    rm.stream(h).close()
    time.sleep(0.8)
    replay = [parse(f) for f in collect(events.view_job(h.job["id"]))]
    kinds = [e for e, _ in replay]
    partial = next((d["content"] for e, d in replay if e == "partial"), "")
    later = "".join(d["content"] for e, d in replay if e == "token")
    final = replay[-1][1].get("text", "")
    suite.check("the reattached view starts with the replayed stage", kinds[0] == "stage", kinds[:3])
    suite.check("then one partial frame with the text typed so far", kinds.count("partial") == 1 and partial.startswith("t0 "),
                partial[:20])
    suite.check("partial + live tokens is exactly the final text — nothing duplicated or lost",
                partial + later == final and kinds[-1] == "done", f"{len(partial)}+{len(later)} vs {len(final)}")
    after_done = [parse(f) for f in collect(events.view_job(h.job["id"]))]
    suite.check("a view of a finished job replays to done and ends",
                [e for e, _ in after_done][-1] == "done" and "token" not in [e for e, _ in after_done])
    seqs = [int(f.split("\n", 1)[0][4:]) for f in collect(events.view_job(h.job["id"])) if f.startswith("id: ")]
    resumed = collect(events.view_job(h.job["id"], after_seq=seqs[0]))
    suite.check("Last-Event-ID resumes after the given milestone", not any(f.startswith(f"id: {seqs[0]}\n") for f in resumed))

    # ------------------------------------------------------------------
    suite.section("[6] Explicit cancel commits nothing")
    h = rm.submit("system.attached", {"tokens": 80, "token_delay_s": 0.03, "write": True, "note": "cancel"}, suite.tenant)
    view = rm.stream(h)
    collect(view, limit=6)
    result = rm.cancel(h.job_uid, suite.tenant)
    rest = [parse(f) for f in view]
    row = suite.wait_status(h.job["id"], {"cancelled", "succeeded", "failed"}, 10)
    suite.check("cancel is acknowledged", result.get("cancelled") is True, result)
    suite.check("the job is CANCELLED", row["status"] == "cancelled", row["status"])
    suite.check("the view ends with a cancelled error frame", rest and rest[-1][0] == "error" and rest[-1][1].get("code") == "cancelled",
                rest[-1] if rest else None)
    suite.check("nothing was committed", suite.drill_writes(h.job_uid) == 0)
    suite.check("stopping took well under the remaining generation time",
                (row["finished_at"] - row["started_at"]).total_seconds() < 2.0)

    queued = rm.submit("system.fast", {"write": True}, suite.tenant)
    result = rm.cancel(queued.job_uid, suite.tenant)
    row = suite.job(queued.job["id"])
    suite.check("a queued job is cancelled outright, never runs",
                result["status"] == "cancelled" and row["status"] == "cancelled" and not get_queue().contains(row["id"]))
    workflow = store.get_workflow(row["workflow_id"])
    suite.check("and its workflow is finished as CANCELLED", workflow["status"] == "cancelled", workflow["status"])

    # The commit CAS: once a cancel is flagged, begin_commit cannot win.
    h = rm.submit("system.fast", {}, suite.tenant, start=False)
    claimed = store.claim(h.job["id"], "cas-probe", 60, deadline_s=None)
    store.request_cancel(h.job["id"], "race")
    suite.check("begin_commit refuses a job whose cancel was requested",
                claimed is not None and store.begin_commit(h.job["id"], "cas-probe") is False)
    h2 = rm.submit("system.fast", {}, suite.tenant, start=False)
    store.claim(h2.job["id"], "cas-probe", 60, deadline_s=None)
    suite.check("and a cancel requested after the commit started does not stop it",
                store.begin_commit(h2.job["id"], "cas-probe") and rm.cancel(str(h2.job["job_uid"]), suite.tenant)["cancelled"] is False)
    execute("UPDATE orch_jobs SET status = 'failed', locked_by = NULL WHERE id = ANY(%s)", [[h.job["id"], h2.job["id"]]])

    # ------------------------------------------------------------------
    suite.section("[7] Retries, backoff with jitter, dead letter and replay")
    workers.start()
    samples = [runtime._backoff_s(3) for _ in range(200)]
    base = runtime.BACKOFF_BASE_S * 4
    suite.check("backoff grows exponentially with full jitter inside [0.5, 1.5] x base",
                min(samples) >= base * 0.5 - 1e-9 and max(samples) <= base * 1.5 + 1e-9 and len(set(samples)) > 150)
    flaky = rm.submit("system.fast", {"fail": "dependency_unavailable", "fail_attempts": 1, "result": "flaky"}, suite.tenant)
    row = suite.wait_status(flaky.job["id"], {"succeeded", "failed", "dead_letter"}, 30)
    suite.check("a retryable failure is retried and then succeeds", row["status"] == "succeeded" and row["attempts"] == 2,
                f"{row['status']} after {row['attempts']}")
    bad = rm.submit("system.fast", {"fail": "invalid_input"}, suite.tenant)
    row = suite.wait_status(bad.job["id"], {"succeeded", "failed", "dead_letter"}, 30)
    suite.check("a non-retryable failure fails at once", row["status"] == "failed" and row["attempts"] == 1,
                f"{row['status']} after {row['attempts']}")
    doomed = rm.submit("system.fast", {"fail": "timeout"}, suite.tenant)
    row = suite.wait_status(doomed.job["id"], {"succeeded", "failed", "dead_letter"}, 40)
    suite.check("a retryable failure that never clears is dead-lettered after its budget",
                row["status"] == "dead_letter" and row["attempts"] == row["max_attempts"], f"{row['status']} {row['attempts']}")
    dlq = recovery.dead_letters(suite.org)
    suite.check("the dead-letter queue lists it", any(d["job_id"] == doomed.job_uid for d in dlq))
    replayed = recovery.replay_dead_letter(doomed.job_uid, suite.tenant)
    row = suite.wait_until(lambda: (lambda j: j if j["attempts"] >= 1 and j["status"] != "queued" else None)(suite.job(doomed.job["id"])), 20)
    suite.check("replay puts it back on the queue and it runs again", replayed["status"] == "queued" and row is not None,
                (row or {}).get("status"))

    attached_fail = rm.submit("system.attached", {"fail": "dependency_unavailable"}, suite.tenant)
    frames = [parse(f) for f in collect(rm.stream(attached_fail))]
    row = suite.wait_status(attached_fail.job["id"], {"failed", "dead_letter", "retrying"}, 10)
    suite.check("an attached job is not retried behind the lawyer's back: it fails with a classified error",
                row["status"] == "failed" and frames[-1] == ("error", frames[-1][1]) and frames[-1][1]["code"] == "dependency_unavailable",
                row["status"])

    # ------------------------------------------------------------------
    suite.section("[8] Timeouts, queue expiry and lost workers")
    slow = rm.submit("system.attached", {"sleep_s": 20}, suite.tenant)
    suite.wait_until(lambda: suite.job(slow.job["id"]).get("status") == "running", 5)
    execute("UPDATE orch_jobs SET deadline_at = NOW() - INTERVAL '1 second' WHERE id = %s", [slow.job["id"]])
    workers.watchdog_pass()
    row = suite.wait_status(slow.job["id"], {"failed", "cancelled", "succeeded"}, 10)
    suite.check("a job past its deadline ends as a timeout", row["status"] == "failed" and row["error_code"] == "timeout",
                f"{row['status']} {row['error_code']}")

    stale = rm.submit("system.fast", {}, suite.tenant, start=False)
    with db_cursor(commit=True) as cur:
        cur.execute("UPDATE orch_jobs SET expires_at = NOW() - INTERVAL '1 second' WHERE id = %s", [stale.job["id"]])
        cur.execute("UPDATE orch_outbox SET available_at = NOW() + INTERVAL '1 hour' WHERE job_id = %s", [stale.job["id"]])
    workers.watchdog_pass()
    row = suite.job(stale.job["id"])
    suite.check("a detached job past its queue TTL expires instead of running late", row["status"] == "expired", row["status"])

    workers.stop()
    lost = rm.submit("system.fast", {"write": True}, suite.tenant, start=False)
    store.claim(lost.job["id"], "dead-worker", 60, deadline_s=None)
    execute("UPDATE orch_jobs SET locked_until = NOW() - INTERVAL '1 second' WHERE id = %s", [lost.job["id"]])
    workers.watchdog_pass()
    row = suite.job(lost.job["id"])
    suite.check("a job whose worker died goes back to the queue with backoff",
                row["status"] == "retrying" and row["execution_mode"] == "detached", row["status"])

    committing = rm.submit("system.fast", {"write": True}, suite.tenant, start=False)
    store.claim(committing.job["id"], "dead-worker", 60, deadline_s=None)
    store.begin_commit(committing.job["id"], "dead-worker")
    execute("UPDATE orch_jobs SET locked_until = NOW() - INTERVAL '1 second' WHERE id = %s", [committing.job["id"]])
    workers.watchdog_pass()
    row = suite.job(committing.job["id"])
    suite.check("a job lost while committing is dead-lettered for review, never retried",
                row["status"] == "dead_letter" and row["error_code"] == "commit_interrupted", f"{row['status']} {row['error_code']}")
    refused = suite.raises(recovery.replay_dead_letter, str(committing.job["job_uid"]), suite.tenant)
    suite.check("and replaying it needs force", isinstance(refused, OrchestrationError) and refused.code == "conflict")

    alive = rm.submit("system.attached", {"sleep_s": 3}, suite.tenant)
    suite.wait_until(lambda: suite.job(alive.job["id"]).get("status") == "running", 5)
    execute("UPDATE orch_jobs SET locked_until = NOW() - INTERVAL '1 second' WHERE id = %s", [alive.job["id"]])
    workers.watchdog_pass()
    row = suite.wait_status(alive.job["id"], {"succeeded", "failed", "retrying"}, 10)
    suite.check("a job still running in this process has its lease renewed, not stolen",
                row["status"] == "succeeded" and row["attempts"] == 1, f"{row['status']} {row['attempts']}")

except Exception as exc:  # noqa: BLE001
    import traceback

    traceback.print_exc()
    suite.check("suite ran to completion", False, f"{type(exc).__name__}: {exc}")
finally:
    workers.stop()
    suite.finish()
