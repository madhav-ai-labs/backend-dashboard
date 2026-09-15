"""Orchestration trust — versions, stale protection, the evidence contract,
provenance, the audit stream and cost accounting.

  * every job carries a version snapshot; a refinement admitted against one draft
    text and run after the lawyer edited it is CANCELLED and commits nothing;
  * CANCEL / REQUEUE / UPDATE / SNAPSHOT decisions are taken as declared, and
    recorded on the job and in the audit stream;
  * the evidence contract: verified → SUCCEEDED, weak support → DEGRADED, a
    guard-rejected answer → VALIDATION_FAILED (never recorded as success, audited
    as AI_RESULT_REJECTED), evidence-only and cached answers carry their ladder level;
  * an AI result has a complete provenance row, written with the job's finish;
  * `audit_events` refuses edits, its hash chain verifies, and a tampered row is
    caught at exactly that row; legacy `services/audit.py` events reach it too;
  * token usage reported by Ollama lands on the job and in the cost ledger.

Self-cleaning. No real model.

    python Backend/scratchpad/orchestration_trust_check.py
"""
from __future__ import annotations

import uuid

from orchestration_fixture import Suite, collect, parse

suite = Suite("trust")

from Backend.db import db_cursor, execute, fetch_one  # noqa: E402
from Backend.llm import adapter  # noqa: E402
from Backend.orchestration import audit, registry, request_manager as rm, runtime, store, validation  # noqa: E402
from Backend.orchestration.contracts import (  # noqa: E402
    DegradationLevel,
    ExecutionMode,
    GroundingKind,
    JobStatus,
    QueueClass,
    SLOClass,
)
from Backend.orchestration.runtime import ExecutorResult  # noqa: E402

artifact_uids: list[str] = []
audit_log_mark = fetch_one("SELECT COALESCE(max(id), 0) AS m FROM audit_logs")["m"]

try:
    # ------------------------------------------------------------------
    suite.section("[1] Version snapshots, and a refinement against a newer draft")
    h = rm.submit("system.fast", {}, suite.tenant, start=False)
    snap = h.job["version_snapshot"]
    suite.check("every job records its pipeline and model versions",
                len(snap.get("pipeline_version") or "") == 16 and "model_version" in snap, snap)

    from Backend.artifacts import service as artifacts
    from Backend.drafting import drafting_router

    draft = "<h2>GROUNDS</h2><p>The applicant has no antecedents.</p><p>The applicant is a resident of Pune.</p>"
    art = artifacts.create_artifact("Orchestration trust check", draft, "bail_regular", None, None, {"template_key": "bail_regular"})
    artifact_uids.append(art["artifact_uid"])
    refine = rm.submit("drafting.refine", {"artifact_uid": art["artifact_uid"], "instruction": "Tighten the grounds"},
                       suite.tenant, start=False)
    admitted = refine.job["version_snapshot"]["inputs"]["artifact"]["content_version"]
    suite.check("a refinement's snapshot names the draft text it was asked about", bool(admitted))
    artifacts.update_artifact(art["artifact_uid"], content=draft + "<p>The lawyer's own later sentence.</p>")
    drafting_router.stream_llm_completion = lambda prompt, **kw: iter(["<p>A refined draft.</p>"])
    ended = runtime.execute_job(refine.job["id"], "trust-check")
    row = suite.job(refine.job["id"])
    stored = artifacts.get_artifact(art["artifact_uid"])
    suite.check("it is CANCELLED as stale, not committed", ended == "cancelled" and row["error_code"] == "stale_input",
                f"{ended} {row['error_code']}")
    suite.check("the lawyer's newer text is untouched", "later sentence" in stored["content"]
                and "A refined draft" not in stored["content"])
    suite.check("the decision is recorded on the job", (row["stale_decision"] or {}).get("action") == "cancel")
    suite.check("and audited", fetch_one("SELECT count(*) AS n FROM audit_events WHERE job_id = %s AND "
                                         "event_type = 'STALE_JOB_DECISION'", [refine.job["id"]])["n"] == 1)

    # ------------------------------------------------------------------
    suite.section("[2] REQUEUE, UPDATE and SNAPSHOT are taken as declared")

    def stale_run(policy: str):
        marker = f"trust-{policy}-{uuid.uuid4().hex[:8]}"
        handle = rm.submit(f"system.stale_{policy}", {"marker": marker}, suite.tenant, start=False)
        execute("INSERT INTO orch_drill_writes (organization_id, job_uid, note) VALUES (%s, %s, %s)",
                [suite.org, str(uuid.uuid4()), marker])  # the input changes while the job waits
        return handle, runtime.execute_job(handle.job["id"], "trust-check")

    h, ended = stale_run("cancel")
    suite.check("CANCEL: cancelled", ended == "cancelled", ended)
    h, ended = stale_run("requeue")
    row = suite.job(h.job["id"])
    suite.check("REQUEUE: back on the queue against the new version, attempt refunded",
                ended == "requeued" and row["status"] == "queued" and row["attempts"] == 0
                and row["version_snapshot"]["inputs"]["drill_marker"]["writes"] == 1 and row["payload"].get("refreshed"),
                f"{ended} {row['status']}")
    h, ended = stale_run("update")
    row = suite.job(h.job["id"])
    suite.check("UPDATE: continues with refreshed inputs", ended == "succeeded" and row["result"].get("refreshed") is True,
                f"{ended} {row['result']}")
    h, ended = stale_run("snapshot")
    row = suite.job(h.job["id"])
    suite.check("SNAPSHOT: finishes against the admitted version and says so",
                ended == "succeeded" and (row["stale_decision"] or {}).get("action") == "snapshot", ended)

    # ------------------------------------------------------------------
    suite.section("[3] The evidence-grounded contract")
    evidence = [{"evidence_id": "E1", "paragraph_id": "p1", "paragraph_number": 3, "text": "The appeal is allowed.",
                 "case_uid": "c1", "chunk_uid": "k1"}]
    cases = {
        "verified → SUCCEEDED": ({"status": "ok", "answer": "Allowed [E1].", "evidence": evidence,
                                  "verification": {"verification_status": "verified"}}, JobStatus.SUCCEEDED, None),
        "weak → DEGRADED": ({"status": "ok", "answer": "Allowed.", "evidence": evidence,
                             "verification": {"verification_status": "weak"}}, JobStatus.DEGRADED, None),
        "guard-rejected → VALIDATION_FAILED": ({"status": "insufficient_evidence", "answer": "I could not verify this.",
                                                "evidence": evidence, "verification": {"answer_allowed": False}},
                                               JobStatus.VALIDATION_FAILED, None),
        "nothing retrieved → an honest SUCCEEDED insufficient": ({"status": "insufficient_evidence", "answer": "",
                                                                  "evidence": [], "verification": {}},
                                                                 JobStatus.SUCCEEDED, None),
        "model down with evidence → DEGRADED at level 4": ({"status": "insufficient_evidence", "answer": "",
                                                           "evidence": evidence, "diagnostics": {"llm_error": "refused"}},
                                                          JobStatus.DEGRADED, DegradationLevel.CORE_NON_AI),
        "failed refresh → the cached analysis at level 3": ({"status": "ok", "answer": "Old [E1].", "evidence": evidence,
                                                            "diagnostics": {"archive": "refresh_failed"},
                                                            "verification": {"verification_status": "verified"}},
                                                           JobStatus.DEGRADED, DegradationLevel.CACHED_RESULT),
    }
    for name, (result, status, level) in cases.items():
        verdict = validation.grounded(result)
        suite.check(name, verdict.status is status and (verdict.degradation or (None,))[0] == level,
                    f"{verdict.status} {verdict.degradation}")
    suite.check("citations are the labels the answer actually uses",
                validation.citations({"answer": "Allowed [E1].", "evidence": evidence})[0]["label"] == "E1")

    def rejected(ctx):
        ctx.stage("validating")
        return ExecutorResult(status=JobStatus.VALIDATION_FAILED, result={"message": "Not supported by the judgment."},
                              result_ref={"type": "research_answer", "id": ctx.job_uid}, validation_status="rejected")

    registry.register(registry.Operation(
        name="system.grounded_probe", feature="system", queue_class=QueueClass.AI, mode=ExecutionMode.ATTACHED,
        slo_class=SLOClass.ATTACHED_AI, grounding=GroundingKind.EVIDENCE_GROUNDED, executor=rejected, max_attempts=1))
    h = rm.submit("system.grounded_probe", {}, suite.tenant)
    frames = [parse(f) for f in collect(rm.stream(h))]
    row = suite.wait_status(h.job["id"], {"validation_failed", "succeeded"})
    suite.check("a rejected result is VALIDATION_FAILED, never succeeded", row["status"] == "validation_failed", row["status"])
    suite.check("its view ends with a validation_failed error, not done",
                frames[-1][0] == "error" and frames[-1][1]["code"] == "validation_failed")
    suite.check("audited as AI_RESULT_REJECTED", fetch_one(
        "SELECT count(*) AS n FROM audit_events WHERE job_id = %s AND event_type = 'AI_RESULT_REJECTED'", [h.job["id"]])["n"] == 1)

    # ------------------------------------------------------------------
    suite.section("[4] Provenance for every AI result")
    h = rm.submit("system.attached", {"tokens": 3, "token_delay_s": 0, "write": True}, suite.tenant)
    rm.stream(h).close()
    suite.wait_status(h.job["id"], {"succeeded"})
    prov = fetch_one("SELECT * FROM ai_provenance WHERE job_id = %s", [h.job["id"]])
    suite.check("a provenance row exists for the result", prov is not None and prov["result_type"] == "drill_write")
    suite.check("with the pipeline version and the full version snapshot",
                prov and prov["pipeline_version"] == h.job["version_snapshot"]["pipeline_version"]
                and prov["version_snapshot"].get("pipeline_version"))
    suite.check("linked to its job and organisation", prov and prov["organization_id"] == suite.org)

    # ------------------------------------------------------------------
    suite.section("[5] The audit stream")
    chain = audit.verify_chain(suite.org)
    suite.check("the organisation's hash chain verifies", chain["ok"] and chain["checked"] > 0, chain)
    from Backend.services.audit import audit_event

    audit_event("document.uploaded", "workspace_document", "trust-check-doc", organization_id=suite.org,
                user_id=suite.tenant.user_id, metadata={"fixture": "trust_check"})
    legacy = fetch_one("SELECT event_type, metadata FROM audit_events WHERE resource_id = 'trust-check-doc' ORDER BY id DESC LIMIT 1")
    suite.check("legacy audit calls also reach the append-only stream, typed",
                legacy and legacy["event_type"] == "DOCUMENT_UPLOADED" and legacy["metadata"]["action"] == "document.uploaded")
    suite.check("the chain still verifies after it", audit.verify_chain(suite.org)["ok"])
    try:
        with db_cursor(commit=False) as cur:  # never committed
            cur.execute("SET LOCAL madhav.audit_maintenance = 'on'")
            cur.execute("SELECT max(id) AS id FROM audit_events WHERE organization_id = %s", [suite.org])
            last = cur.fetchone()["id"]
            cur.execute("SELECT id FROM audit_events WHERE organization_id = %s AND id < %s ORDER BY id DESC LIMIT 1",
                        [suite.org, last])
            target = cur.fetchone()["id"]
            cur.execute("UPDATE audit_events SET metadata = metadata || '{\"tampered\": true}' WHERE id = %s", [target])
            tampered = audit.verify_chain(suite.org, cur=cur)
        suite.check("a row edited behind the trigger is caught, at exactly that row",
                    tampered["ok"] is False and tampered["first_bad_id"] == target, tampered)
    except Exception as exc:  # noqa: BLE001
        suite.check("a row edited behind the trigger is caught", False, f"{type(exc).__name__}: {exc}")
    suite.check("and the real chain is intact (nothing was committed)", audit.verify_chain(suite.org)["ok"])

    # ------------------------------------------------------------------
    suite.section("[6] Cost and token accounting from Ollama's usage fields")
    real_stream = adapter._stream_ollama

    def ollama_with_usage(settings, system_prompt, user_prompt, *, preset, max_tokens):  # noqa: ANN001
        for t in ("One ", "two ", "three"):
            yield t
        adapter._set_usage({"prompt_eval_count": 41, "eval_count": 17, "total_duration": 750_000_000})

    adapter._stream_ollama = ollama_with_usage
    try:
        h = rm.submit("system.attached", {"tokens": 3, "use_model": True}, suite.tenant)
        rm.stream(h).close()
        row = suite.wait_status(h.job["id"], {"succeeded", "failed"})
    finally:
        adapter._stream_ollama = real_stream
    suite.check("the model's reported token counts are on the job",
                row["tokens_input"] == 41 and row["tokens_output"] == 17 and row["llm_latency_ms"] == 750,
                f"{row['status']} {row['tokens_input']}/{row['tokens_output']} {row['llm_latency_ms']}ms {row['error_detail']}")
    usage = fetch_one("SELECT * FROM usage_events WHERE event_type = 'model_call' AND metadata->>'job_uid' = %s",
                      [str(h.job["job_uid"])])
    suite.check("and in the cost ledger, per model", usage is not None and usage["tokens_input"] == 41
                and usage["model_name"] == row["model_name"])
    suite.check("a local model costs nothing by default", usage is not None and float(usage["cost_estimate"]) == 0.0)

except Exception as exc:  # noqa: BLE001
    import traceback

    traceback.print_exc()
    suite.check("suite ran to completion", False, f"{type(exc).__name__}: {exc}")
finally:
    from Backend.drafting import drafting_router

    for uid in artifact_uids:
        execute("DELETE FROM notifications WHERE entity_type = 'workspace_artifact' AND entity_uid = %s", [uid])
        execute("DELETE FROM workspace_artifacts WHERE artifact_uid::text = %s", [uid])
    execute("DELETE FROM audit_logs WHERE id > %s AND metadata->>'fixture' = 'trust_check'", [audit_log_mark])
    suite.finish()
