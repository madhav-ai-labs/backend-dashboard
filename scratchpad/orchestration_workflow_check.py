"""Orchestration workflows — durable DAGs on top of the queues.

  * sequencing and fan-out / fan-in: a → (b, c) → d, with d receiving b's and c's
    results, and never starting before both finish;
  * a failed step skips what depends on it and the workflow ends PARTIALLY_FAILED;
  * a retryable failure is retried at the JOB level — completed steps never re-run;
  * cancelling a workflow cancels every job still active in it;
  * the workflow event stream carries every step's milestones and ends with the
    workflow's final state;
  * `documents.ingest` end to end: the upload returns at once, extraction runs in
    the background, the document ends `completed` with its intelligence recorded —
    and a document deleted while waiting cancels its extraction (stale CANCEL);
  * Refresh-all (`POST /research/refresh`, through the Research loader) runs one
    detached `research.generate` job per preset at user priority and the analyses
    land in the archive.

Real worker pools in this process. Model generation is a counting fake.
Self-cleaning.

    python Backend/scratchpad/orchestration_workflow_check.py
"""
from __future__ import annotations

import time

from orchestration_fixture import Suite, parse

suite = Suite("workflow")

from fastapi.testclient import TestClient  # noqa: E402

from Backend.db import db_cursor, execute, fetch_all, fetch_one  # noqa: E402
from Backend.orchestration import events, request_manager as rm, runtime, store, workers  # noqa: E402

runtime.BACKOFF_BASE_S = 0.3
runtime.BACKOFF_CAP_S = 2.0
doc_uids: list[str] = []
analysis_mark = fetch_one("SELECT COALESCE(max(id), 0) AS m FROM research_analyses")["m"]
version_mark = fetch_one("SELECT COALESCE(max(id), 0) AS m FROM case_source_versions")["m"]


def workflow_done(workflow_id: int, timeout_s: float = 40.0) -> dict:
    return suite.wait_until(lambda: (lambda w: w if w and w["status"] not in ("created", "running") else None)(
        store.get_workflow(workflow_id)), timeout_s) or store.get_workflow(workflow_id)


def jobs_by_step(workflow_id: int) -> dict[str, dict]:
    return {j["step_key"]: j for j in store.jobs_for_workflow(workflow_id)}


try:
    workers.start()

    # ------------------------------------------------------------------
    suite.section("[1] Sequencing, fan-out and fan-in")
    h = rm.submit("system.workflow", {"sleep_s": 0.3}, suite.tenant)
    initial = {j["step_key"]: j["status"] for j in h.jobs}
    suite.check("the root is queued; everything that depends on it waits",
                initial == {"a": "queued", "b": "created", "c": "created", "d": "created"}, initial)
    wf = workflow_done(h.workflow["id"])
    steps = jobs_by_step(h.workflow["id"])
    suite.check("the workflow SUCCEEDED", wf["status"] == "succeeded", wf["status"])
    suite.check("b and c started only after a finished",
                steps["b"]["started_at"] >= steps["a"]["finished_at"] and steps["c"]["started_at"] >= steps["a"]["finished_at"])
    suite.check("d started only after both b and c finished",
                steps["d"]["started_at"] >= max(steps["b"]["finished_at"], steps["c"]["finished_at"]))
    inputs = steps["d"]["payload"].get("inputs") or {}
    suite.check("d received b's and c's results (fan-in)",
                (inputs.get("b") or {}).get("echo") == "b" and (inputs.get("c") or {}).get("echo") == "c", list(inputs))
    suite.check("progress is recorded", wf["progress"].get("total") == 4 and wf["progress"].get("done") == 4, wf["progress"])
    suite.check("the request is completed", store.get_request(h.request["id"])["status"] == "completed")

    frames = [parse(f) for f in events.view_workflow(h.workflow["id"], poll_s=0.1)]
    step_ids = {d.get("job_id") for e, d in frames if e == "stage"}
    suite.check("the workflow stream carries every step's milestones", len(step_ids) == 4, len(step_ids))
    suite.check("and ends with the workflow's final state", frames[-1][0] == "workflow" and frames[-1][1]["status"] == "succeeded")

    # ------------------------------------------------------------------
    suite.section("[2] A failed step: dependents skipped, workflow PARTIALLY_FAILED")
    h = rm.submit("system.workflow", {"fail_step": "c", "fail_code": "invalid_input"}, suite.tenant)
    wf = workflow_done(h.workflow["id"])
    steps = jobs_by_step(h.workflow["id"])
    suite.check("c failed", steps["c"]["status"] == "failed", steps["c"]["status"])
    suite.check("b still succeeded", steps["b"]["status"] == "succeeded")
    suite.check("d was skipped, never run", steps["d"]["status"] == "cancelled" and steps["d"]["started_at"] is None)
    suite.check("the workflow is PARTIALLY_FAILED with c's error", wf["status"] == "partially_failed"
                and wf["error_code"] == "invalid_input", f"{wf['status']} {wf['error_code']}")

    # ------------------------------------------------------------------
    suite.section("[3] Job-level retry: completed steps are never re-run")
    h = rm.submit("system.workflow", {"fail_step": "b", "fail_code": "dependency_unavailable", "fail_attempts": 1}, suite.tenant)
    wf = workflow_done(h.workflow["id"])
    steps = jobs_by_step(h.workflow["id"])
    suite.check("the workflow still SUCCEEDED", wf["status"] == "succeeded", wf["status"])
    suite.check("b was retried", steps["b"]["attempts"] == 2, steps["b"]["attempts"])
    suite.check("a and c ran exactly once", steps["a"]["attempts"] == 1 and steps["c"]["attempts"] == 1)

    # ------------------------------------------------------------------
    suite.section("[4] Cancelling a workflow cancels everything still active")
    h = rm.submit("system.workflow", {"sleep_s": 3}, suite.tenant)
    suite.wait_until(lambda: jobs_by_step(h.workflow["id"])["a"]["status"] == "running", 10)
    result = rm.cancel_workflow(str(h.workflow["workflow_uid"]), suite.tenant)
    wf = workflow_done(h.workflow["id"], 20)
    steps = jobs_by_step(h.workflow["id"])
    suite.check("cancel reached the jobs", result["cancelled_jobs"] >= 1, result)
    suite.check("every job is cancelled and nothing downstream ran",
                all(j["status"] == "cancelled" for j in steps.values()) and steps["d"]["started_at"] is None,
                {k: j["status"] for k, j in steps.items()})
    suite.check("the workflow is CANCELLED", wf["status"] == "cancelled", wf["status"])

    # ------------------------------------------------------------------
    suite.section("[5] documents.ingest — upload returns at once, extraction in the background")
    from Backend.main import app

    client = TestClient(app)
    text = ("IN THE HIGH COURT OF TESTLAND\n\nOn 12 March 2019 the petition was filed.\n\n"
            "Whether the notice under Section 7 was valid is the issue.\n\n") * 5
    started = time.monotonic()
    r = client.post("/documents/upload", files={"file": ("orch-workflow-check.txt", text.encode(), "text/plain")})
    elapsed = time.monotonic() - started
    body = r.json()
    if r.status_code == 200:
        doc_uids.append(body["document_uid"])
    suite.check("the upload answers 200 with the document and its workflow",
                r.status_code == 200 and body.get("workflow_id") and body.get("job_id"), r.text[:120])
    suite.check("the document is pending until extraction runs", body.get("extraction_status") == "pending")
    suite.check("the upload did not wait for extraction", elapsed < 5.0, f"{elapsed:.2f}s")
    wf_row = store.get_workflow(uid=body["workflow_id"])
    wf = workflow_done(wf_row["id"], 60)
    doc = fetch_one("SELECT extraction_status, metadata, (SELECT count(*) FROM workspace_document_chunks c "
                    "WHERE c.document_id = d.id) AS chunks FROM workspace_documents d WHERE document_uid = %s",
                    [body["document_uid"]])
    suite.check("the ingest workflow SUCCEEDED", wf["status"] == "succeeded", wf["status"])
    suite.check("the document is completed, chunked, with its intelligence recorded",
                doc["extraction_status"] == "completed" and doc["chunks"] >= 1
                and "document_intelligence" in (doc["metadata"] or {}), f"{doc['extraction_status']} {doc['chunks']}")
    steps = jobs_by_step(wf_row["id"])
    suite.check("extraction ran on the HEAVY pool, the rest on FAST",
                steps["extract"]["queue_class"] == "heavy" and steps["finalise"]["queue_class"] == "fast")
    follow = client.get(f"/workflows/{body['workflow_id']}")
    suite.check("GET /workflows/{id} reports it", follow.status_code == 200 and follow.json()["status"] == "succeeded")

    workers.stop()
    r = client.post("/documents/upload", files={"file": ("orch-workflow-deleted.txt", text.encode(), "text/plain")})
    body = r.json()
    doc_uids.append(body["document_uid"])
    execute("UPDATE workspace_documents SET is_deleted = TRUE WHERE document_uid = %s", [body["document_uid"]])
    workers.start()
    wf = workflow_done(store.get_workflow(uid=body["workflow_id"])["id"], 40)
    extract = jobs_by_step(wf["id"])["extract"]
    suite.check("a document deleted while waiting cancels its extraction, it is not processed",
                extract["status"] == "cancelled" and extract["error_code"] == "stale_input",
                f"{extract['status']} {extract['error_code']}")
    suite.check("and the workflow ends CANCELLED or FAILED, never succeeded", wf["status"] in ("cancelled", "failed"),
                wf["status"])

    # ------------------------------------------------------------------
    suite.section("[6] Refresh-all — one background research.generate job per preset")
    from Backend.research import service

    calls: list[str] = []

    def fake_generate(prompt, preset, priority):  # noqa: ANN001
        calls.append(preset.id if preset else "")
        return ("- The court allowed the appeal [E1].", None)

    real_generate = service._generate
    service._generate = fake_generate
    case = fetch_one(
        """
        SELECT s.case_uid FROM legal_semantic_chunks s JOIN legal_cases c ON c.case_uid = s.case_uid
        WHERE NOT EXISTS (SELECT 1 FROM research_analyses r WHERE r.case_uid = s.case_uid)
        GROUP BY s.case_uid HAVING count(*) BETWEEN 8 AND 40 ORDER BY s.case_uid DESC LIMIT 1
        """
    )["case_uid"]
    try:
        r = client.post("/research/refresh", json={"case_uid": case, "presets": ["key-points", "legal-test"]})
        body = r.json()
        suite.check("Refresh-all answers 202 Accepted with what each preset became",
                    r.status_code == 202 and body.get("requested") == {"key-points": "created", "legal-test": "created"},
                    r.text[:160])
        jobs = fetch_all("SELECT * FROM orch_jobs WHERE operation = 'research.generate' AND case_uid = %s ORDER BY id",
                         [case])
        suite.check("one detached job per preset, at Refresh-all's user priority (P0 rank 1)",
                    len(jobs) == 2 and all(j["execution_mode"] == "detached" and (j["gate_priority"], j["gate_rank"]) == (0, 1)
                                           for j in jobs),
                    [(j["execution_mode"], j["gate_priority"], j["gate_rank"]) for j in jobs])
        suite.check("the response carries no job ids", "job_id" not in r.text, r.text[:80])
        done = suite.wait_until(lambda: all(store.get_job(j["id"])["status"] in ("succeeded", "degraded", "failed",
                                                                                  "validation_failed")
                                            for j in jobs), 90)
        suite.check("both jobs finished", bool(done), [store.get_job(j["id"])["status"] for j in jobs])
        archived = fetch_all("SELECT preset FROM research_analyses WHERE case_uid = %s AND status = 'current'", [case])
        suite.check("both analyses landed in the archive", {a["preset"] for a in archived} >= {"key-points", "legal-test"},
                    [a["preset"] for a in archived])
        r = client.post("/research/refresh", json={"case_uid": case})
        suite.check("with nothing stale, Refresh-all says so instead of queueing work", r.status_code == 422, r.status_code)
    finally:
        service._generate = real_generate
        with db_cursor(commit=True) as cur:
            cur.execute("UPDATE research_analyses SET superseded_by = NULL WHERE case_uid = %s AND id > %s", [case, analysis_mark])
            cur.execute("DELETE FROM research_analyses WHERE case_uid = %s AND id > %s", [case, analysis_mark])
            cur.execute("DELETE FROM case_source_versions WHERE case_uid = %s AND id > %s", [case, version_mark])
            cur.execute("DELETE FROM research_load_events WHERE case_uid = %s", [case])

except Exception as exc:  # noqa: BLE001
    import traceback

    traceback.print_exc()
    suite.check("suite ran to completion", False, f"{type(exc).__name__}: {exc}")
finally:
    workers.stop()
    for uid in doc_uids:
        row = fetch_one("SELECT id, storage_path FROM workspace_documents WHERE document_uid = %s", [uid])
        if row:
            execute("DELETE FROM notifications WHERE entity_type = 'workspace_document' AND entity_uid = %s", [uid])
            execute("DELETE FROM workspace_document_chunks WHERE document_id = %s", [row["id"]])
            execute("DELETE FROM workspace_documents WHERE id = %s", [row["id"]])
            try:
                import os

                os.remove(row["storage_path"])
            except OSError:
                pass
    suite.finish()
