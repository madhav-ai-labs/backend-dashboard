"""Orchestration contracts — the vocabulary and the registry are complete and consistent.

  * every registered operation states everything the Request Manager needs
    (executor or workflow, a stale policy for its version inputs, a
    controlled-failure rung, a timeout and a retry budget);
  * evidence-grounded work runs on the AI pool; workflow steps are internal;
  * the error taxonomy maps onto HTTP the way clients rely on (429/503 carry
    Retry-After; nothing unknown is accepted);
  * the priority classes map onto the one model gate as §14 says;
  * the schema is idempotent and its append-only audit trigger is in force;
  * the cache refuses keys without a tenant or a version.

No model, no workers. Self-cleaning (it creates nothing).

    python Backend/scratchpad/orchestration_contracts_check.py
"""
from __future__ import annotations

import sys
from pathlib import Path

_BACKEND_DIR = Path(__file__).resolve().parents[1]
_PROJECT_ROOT = _BACKEND_DIR.parent
for candidate in (_PROJECT_ROOT, _BACKEND_DIR):
    if str(candidate) not in sys.path:
        sys.path.insert(0, str(candidate))

from Backend.db import db_cursor, fetch_one  # noqa: E402
from Backend.orchestration import cache, registry  # noqa: E402
from Backend.orchestration.contracts import (  # noqa: E402
    ERRORS,
    GATE_MAPPING,
    PRIORITY_ORDER,
    SLO_TARGETS,
    GroundingKind,
    OrchestrationError,
    PriorityClass,
    QueueClass,
    SLOClass,
    classify_exception,
    demote,
)

PASS = 0
FAIL = 0


def check(name: str, ok: bool, detail: str = "") -> None:
    global PASS, FAIL
    print(f"  {'PASS' if ok else 'FAIL'}  {name}" + (f" -- {detail}" if detail else ""))
    if ok:
        PASS += 1
    else:
        FAIL += 1


def raises(exc_type, fn, *args, **kwargs) -> bool:
    try:
        fn(*args, **kwargs)
    except exc_type:
        return True
    except Exception:
        return False
    return False


print("\n[1] Every operation is fully declared")
ops = registry.all_operations()
check("operations are registered", len(ops) > 0, f"{len(ops)} operations")
incomplete = {op.name: op.missing_declarations() for op in ops if op.missing_declarations()}
check("no operation is missing a declaration", not incomplete, str(incomplete))
check("evidence-grounded operations run on the AI pool",
      all(op.queue_class is QueueClass.AI for op in ops if op.grounding is GroundingKind.EVIDENCE_GROUNDED))
workflow_ops = [op for op in ops if op.workflow]
check("workflow operations exist", bool(workflow_ops), ", ".join(op.name for op in workflow_ops))
for op in ops:
    if op.mode.value == "attached":
        target = SLO_TARGETS[op.slo_class]
        if target.reject_above_wait_s is None:
            check(f"{op.name}: attached work has an admission ceiling", False)
check("every pipeline version is a stable hash", all(len(op.pipeline_version) == 16 for op in ops))
check("an unknown operation is invalid input", raises(OrchestrationError, registry.get, "no.such.operation"))

print("\n[2] Error taxonomy")
check("429 for quota_exceeded", ERRORS["quota_exceeded"].http_status == 429)
check("503 for admission_rejected and dependency_unavailable",
      ERRORS["admission_rejected"].http_status == 503 and ERRORS["dependency_unavailable"].http_status == 503)
check("capacity refusals are retryable, a quota is not blindly retried",
      ERRORS["admission_rejected"].retryable and not ERRORS["quota_exceeded"].retryable)
check("validation_failed, stale_input and cancelled are never retried",
      not any(ERRORS[c].retryable for c in ("validation_failed", "stale_input", "cancelled", "commit_interrupted")))
check("an unknown code is refused", raises(ValueError, OrchestrationError, "made_up"))
err = OrchestrationError("quota_exceeded", "slow down", retry_after_s=12.34, data={"quota": {"scope": "user"}})
check("as_dict carries retry_after and data", err.as_dict() == {"code": "quota_exceeded", "message": "slow down",
                                                                "retry_after_s": 12.3, "quota": {"scope": "user"}})


class ConnectError(Exception):
    pass


class ReadTimeout(Exception):
    pass


check("a refused connection is dependency_unavailable", classify_exception(ConnectError("x")).code == "dependency_unavailable")
check("a read timeout is timeout", classify_exception(ReadTimeout("x")).code == "timeout")
check("anything else is internal", classify_exception(KeyError("x")).code == "internal")
from fastapi import HTTPException  # noqa: E402

check("an HTTPException keeps its meaning", classify_exception(HTTPException(404, "gone")).code == "not_found")

print("\n[3] Priority classes onto the one model gate")
check("URGENT and NORMAL share P0, URGENT ranked first",
      GATE_MAPPING[PriorityClass.URGENT][0] == GATE_MAPPING[PriorityClass.NORMAL][0] == 0
      and GATE_MAPPING[PriorityClass.URGENT][1] < GATE_MAPPING[PriorityClass.NORMAL][1])
check("BACKGROUND is P1, BULK is P3", GATE_MAPPING[PriorityClass.BACKGROUND][0] == 1 and GATE_MAPPING[PriorityClass.BULK][0] == 3)
check("demotion moves one class down and stops at BULK",
      demote(PriorityClass.URGENT) is PriorityClass.NORMAL and demote(PriorityClass.BULK) is PriorityClass.BULK)
check("every class is mapped", set(GATE_MAPPING) == set(PRIORITY_ORDER))
check("every SLO class has targets", set(SLO_TARGETS) == set(SLOClass))
healing = [op for op in ops if op.gate_priority_override is not None]
check("gate overrides stay inside P0–P3", all(0 <= op.gate_priority_override <= 3 for op in healing))

print("\n[4] Schema")
sql = (_BACKEND_DIR / "schema" / "request_orchestration.sql").read_text(encoding="utf-8")
try:
    with db_cursor(commit=True) as cur:
        cur.execute(sql)
        cur.execute(sql)
    check("the schema applies twice without error", True)
except Exception as exc:
    check("the schema applies twice without error", False, str(exc))
tables = ["orch_requests", "orch_workflows", "orch_jobs", "orch_tasks", "orch_job_events", "orch_outbox",
          "orch_queue_items", "quota_limits", "rate_buckets", "fair_share", "operation_stats", "dependency_health",
          "dependency_health_events", "ai_provenance", "audit_events", "orch_drill_writes"]
missing = [t for t in tables if not fetch_one("SELECT to_regclass(%s) AS t", [f"public.{t}"])["t"]]
check("every orchestration table exists", not missing, str(missing))
defaults = fetch_one("SELECT count(*) AS n FROM quota_limits WHERE plan_type = 'default'")["n"]
check("default quota limits are seeded", defaults >= 10, f"{defaults} rows")
from Backend.orchestration import audit  # noqa: E402

for verb, statement in (("UPDATE", "UPDATE audit_events SET event_type = 'x' WHERE id = %s"),
                        ("DELETE", "DELETE FROM audit_events WHERE id = %s")):
    try:
        with db_cursor(commit=False) as cur:  # rolled back either way: nothing is left behind
            audit.write(cur, "CONTRACT_CHECK", organization_id=None, metadata={"probe": verb})
            cur.execute("SELECT max(id) AS id FROM audit_events")
            cur.execute(statement, [cur.fetchone()["id"]])
        check(f"audit_events refuses {verb}", False, "the statement went through")
    except Exception as exc:
        check(f"audit_events refuses {verb}", "append-only" in str(exc), type(exc).__name__)

print("\n[5] Cache keys cannot forget tenant or version")
check("a case key without a version is refused", raises(ValueError, cache.key, "case", tenant=1))
check("a permission key without a tenant is refused", raises(ValueError, cache.key, "permissions", user=3))
check("a full key is deterministic", cache.key("case", tenant=1, version=4, part="metadata") == "case:t1:part=metadata:v4")

print()
if FAIL:
    print(f"{FAIL} FAILED, {PASS} passed")
    sys.exit(1)
print(f"ALL PASS ({PASS} passed)")
