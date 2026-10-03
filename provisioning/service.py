"""The provisioning service: idempotent, resumable, one transaction per step.

    start(actor, kind=..., idempotency_key=..., input=...)  -> run
    resume(actor, run_uid)                                  -> run
    get(actor, run_uid) / list_runs(actor)                  -> runs
    plan(kind, input)                                       -> what a run would do

Three properties, each with a mechanism rather than a convention:

* **Idempotent.** `(kind, idempotency_key)` is unique in the database for real
  runs, so a retried request — a timeout, a double-click, a re-run script —
  finds the existing run and resumes it. It cannot create a second
  organization.
* **Recoverable.** Each step commits on its own. A failure leaves the steps
  before it committed, the run `partial`, and the organization in
  `provisioning_failed` — which `context_is_usable` refuses, so a half-built
  workspace never looks finished. `resume` re-runs only what is pending or
  failed.
* **Serialized.** A run holds `pg_try_advisory_lock('prov:<uid>')` while it
  works, so two resumers (a console click and a cron, say) cannot interleave.

A dry run plans every step and writes nothing at all.
"""
from __future__ import annotations

import logging
from typing import Any

from Backend.authz import audit as authz_audit, lifecycle
from Backend.authz.guard import require_capability
from Backend.authz.principal import Principal
from Backend.db import as_jsonb, db_cursor, fetch_all, fetch_one, to_jsonable
from Backend.provisioning import steps as step_defs
from Backend.provisioning.steps import StepContext, StepFailed

log = logging.getLogger("madhav.provisioning")

#: Run states. `partial` is the important one: some steps succeeded, the run can
#: be resumed, and nothing pretends to be finished.
TERMINAL = ("succeeded", "cancelled")


class ProvisioningError(Exception):
    def __init__(self, code: str, message: str, *, status: int = 400):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


def _authorize(actor: Principal) -> None:
    """Platform staff only, and only the admin role: provisioning a customer is
    not a read. Never reachable by an organization's own administrators."""
    require_capability("platform.provisioning.run", who=actor)


def plan(kind: str, input_data: dict[str, Any]) -> dict[str, Any]:
    """What a run of this kind would do, without touching anything."""
    try:
        defs = step_defs.for_kind(kind)
    except StepFailed as exc:
        raise ProvisioningError("invalid", str(exc), status=422) from None
    return {"kind": kind, "steps": [{"step": st.name, "describe": st.describe} for st in defs],
            "input": input_data}


def start(actor: Principal, *, kind: str, idempotency_key: str, input_data: dict[str, Any],
          dry_run: bool = False) -> dict[str, Any]:
    """Begin (or resume) a provisioning run."""
    _authorize(actor)
    try:
        defs = step_defs.for_kind(kind)
    except StepFailed as exc:
        raise ProvisioningError("invalid", str(exc), status=422) from None
    key = (idempotency_key or "").strip()
    if not 3 <= len(key) <= 200:
        raise ProvisioningError("invalid", "An idempotency key of 3 to 200 characters is required.", status=422)

    if dry_run:
        # Nothing is written: not the run, not a step, not a row.
        return {"dry_run": True, "kind": kind, "idempotency_key": key,
                "plan": plan(kind, input_data), "would_write": False}

    existing = fetch_one(
        "SELECT run_uid::text AS uid, status FROM provisioning_runs "
        "WHERE kind = %s AND idempotency_key = %s AND dry_run = false", [kind, key])
    if existing is not None:
        # A retry. Resume rather than create a second organization.
        if existing["status"] in TERMINAL:
            return get(actor, existing["uid"])
        return resume(actor, existing["uid"])

    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            INSERT INTO provisioning_runs (kind, idempotency_key, status, dry_run, requested_by, input)
            VALUES (%s, %s, 'pending', false, %s, %s)
            ON CONFLICT (kind, idempotency_key) WHERE dry_run = false DO NOTHING
            RETURNING id, run_uid::text AS uid
            """,
            [kind, key, actor.user_id, as_jsonb(input_data)],
        )
        row = cur.fetchone()
        if row is None:
            # Another request created it between the check and the insert: the
            # unique index decided, and we resume its run instead.
            found = fetch_one("SELECT run_uid::text AS uid FROM provisioning_runs "
                              "WHERE kind = %s AND idempotency_key = %s AND dry_run = false", [kind, key])
            return resume(actor, found["uid"])
        run_id = int(row["id"])
        for position, st in enumerate(defs):
            cur.execute(
                "INSERT INTO provisioning_steps (run_id, step, position, status) VALUES (%s, %s, %s, 'pending') "
                "ON CONFLICT (run_id, step) DO NOTHING", [run_id, st.name, position])
        authz_audit.change(cur, actor, "PROVISIONING_STARTED", organization_id=None,
                           resource_type="provisioning_run", resource_id=row["uid"], action="org.manage",
                           new={"kind": kind, "idempotency_key": key})
    return _execute(actor, row["uid"])


def resume(actor: Principal, run_uid: str) -> dict[str, Any]:
    """Re-run the steps that have not succeeded. Safe to call repeatedly."""
    _authorize(actor)
    run = _run_row(run_uid)
    if run["status"] in TERMINAL:
        return get(actor, run_uid)
    with db_cursor(commit=True) as cur:
        authz_audit.change(cur, actor, "PROVISIONING_RESUMED", organization_id=run.get("organization_id"),
                           resource_type="provisioning_run", resource_id=run_uid, action="org.manage",
                           previous={"status": run["status"]})
    return _execute(actor, run_uid)


def _execute(actor: Principal, run_uid: str) -> dict[str, Any]:
    """Run each pending or failed step in order, one transaction each."""
    run = _run_row(run_uid)
    defs = step_defs.for_kind(run["kind"])
    with db_cursor(commit=True) as cur:
        cur.execute("SELECT pg_try_advisory_lock(hashtext(%s)) AS got", [f"prov:{run_uid}"])
        if not cur.fetchone()["got"]:
            raise ProvisioningError("conflict", "This provisioning run is already being worked on.", status=409)
    try:
        _set_run(run_uid, status="running", started=True)
        results = _step_results(run["id"])
        failure: dict[str, Any] | None = None
        for st in defs:
            state = _step_row(run["id"], st.name)
            if state and state["status"] == "succeeded":
                results[st.name] = dict(state["result"] or {})
                continue
            outcome = _run_step(actor, run_uid, st, results)
            if outcome["status"] == "succeeded":
                results[st.name] = outcome["result"]
                continue
            failure = outcome
            break
        return _finish(actor, run_uid, results, failure)
    finally:
        with db_cursor(commit=True) as cur:
            cur.execute("SELECT pg_advisory_unlock(hashtext(%s))", [f"prov:{run_uid}"])


def _run_step(actor: Principal, run_uid: str, st: step_defs.Step, results: dict[str, dict]) -> dict[str, Any]:
    """One step, one transaction. A failure rolls back only this step."""
    run = _run_row(run_uid)
    with db_cursor(commit=True) as cur:
        cur.execute("UPDATE provisioning_steps SET status = 'running', attempts = attempts + 1, "
                    "started_at = COALESCE(started_at, NOW()) WHERE run_id = %s AND step = %s",
                    [run["id"], st.name])
    try:
        with db_cursor(commit=True) as cur:
            ctx = StepContext(cur=cur, run=run, input=dict(run["input"] or {}), results=dict(results),
                              actor=actor)
            result = st.run(ctx) or {}
            cur.execute(
                "UPDATE provisioning_steps SET status = 'succeeded', result = %s, error = NULL, "
                "finished_at = NOW() WHERE run_id = %s AND step = %s",
                [as_jsonb(to_jsonable(result)), run["id"], st.name])
            # The organization this run is building, recorded as soon as it exists.
            org_id = result.get("organization_id") or ctx.organization_id
            if org_id:
                cur.execute("UPDATE provisioning_runs SET organization_id = %s WHERE id = %s AND "
                            "(organization_id IS NULL OR organization_id = %s)", [org_id, run["id"], org_id])
            contract_id = (results.get("contract_active") or {}).get("contract_id") or result.get("contract_id")
            if contract_id:
                cur.execute("UPDATE provisioning_runs SET contract_id = %s WHERE id = %s AND contract_id IS NULL",
                            [contract_id, run["id"]])
            authz_audit.change(cur, actor, "PROVISIONING_STEP_SUCCEEDED", organization_id=org_id,
                               resource_type="provisioning_step", resource_id=f"{run_uid}:{st.name}",
                               action="org.manage", new={"step": st.name})
        return {"status": "succeeded", "result": to_jsonable(result)}
    except Exception as exc:                                # noqa: BLE001 - recorded, then reported
        retryable = getattr(exc, "retryable", True)
        message = str(exc) or type(exc).__name__
        log.info("provisioning %s step %s failed: %s", run_uid, st.name, message)
        with db_cursor(commit=True) as cur:
            cur.execute("UPDATE provisioning_steps SET status = 'failed', error = %s, finished_at = NOW() "
                        "WHERE run_id = %s AND step = %s", [message[:2000], run["id"], st.name])
            authz_audit.change(cur, actor, "PROVISIONING_STEP_FAILED",
                               organization_id=run.get("organization_id"),
                               resource_type="provisioning_step", resource_id=f"{run_uid}:{st.name}",
                               action="org.manage", reason=message[:500], new={"step": st.name})
        return {"status": "failed", "step": st.name, "error": message, "retryable": bool(retryable)}


def _finish(actor: Principal, run_uid: str, results: dict[str, dict],
            failure: dict[str, Any] | None) -> dict[str, Any]:
    run = _run_row(run_uid)
    org_id = run.get("organization_id")
    if failure is None:
        _set_run(run_uid, status="succeeded", result={"steps": results}, finished=True)
        with db_cursor(commit=True) as cur:
            authz_audit.change(cur, actor, "PROVISIONING_COMPLETED", organization_id=org_id,
                               resource_type="provisioning_run", resource_id=run_uid, action="org.manage",
                               new={"organization_id": org_id})
        return get(actor, run_uid)

    # Partial, not failed, when something was already built: the distinction is
    # what tells an operator whether to resume or to start again.
    done = [name for name, state in _step_states(run["id"]).items() if state == "succeeded"]
    status = "partial" if done else "failed"
    _set_run(run_uid, status=status, result={"steps": results}, error=failure["error"], finished=True)
    if org_id:
        # A half-built organization must not look finished to anyone.
        with db_cursor(commit=True) as cur:
            try:
                lifecycle.transition(cur, int(org_id), "provisioning_failed", actor=actor,
                                     reason=f"provisioning step {failure['step']} failed")
            except lifecycle.LifecycleError:
                pass            # already active (a later resume finished it) — leave it alone
    return get(actor, run_uid)


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------

_RUN_COLS = ("id, run_uid::text AS uid, kind, idempotency_key, status, dry_run, organization_id, contract_id, "
             "requested_by, input, result, error, started_at, finished_at, created_at")


def _run_row(run_uid: str) -> dict[str, Any]:
    try:
        row = fetch_one(f"SELECT {_RUN_COLS} FROM provisioning_runs WHERE run_uid::text = %s", [run_uid])
    except Exception:
        row = None
    if row is None:
        raise ProvisioningError("not_found", "No such provisioning run.", status=404)
    return dict(row)


def _step_row(run_id: int, step: str) -> dict[str, Any] | None:
    return fetch_one("SELECT step, status, attempts, result, error FROM provisioning_steps "
                     "WHERE run_id = %s AND step = %s", [run_id, step])


def _step_results(run_id: int) -> dict[str, dict]:
    rows = fetch_all("SELECT step, status, result FROM provisioning_steps WHERE run_id = %s", [run_id])
    return {r["step"]: dict(r["result"] or {}) for r in rows if r["status"] == "succeeded"}


def _step_states(run_id: int) -> dict[str, str]:
    rows = fetch_all("SELECT step, status FROM provisioning_steps WHERE run_id = %s", [run_id])
    return {r["step"]: r["status"] for r in rows}


def _set_run(run_uid: str, *, status: str, result: dict | None = None, error: str | None = None,
             started: bool = False, finished: bool = False) -> None:
    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            UPDATE provisioning_runs
               SET status = %s,
                   result = COALESCE(%s, result),
                   error = %s,
                   started_at = CASE WHEN %s THEN COALESCE(started_at, NOW()) ELSE started_at END,
                   finished_at = CASE WHEN %s THEN NOW() ELSE finished_at END
             WHERE run_uid::text = %s
            """,
            [status, as_jsonb(to_jsonable(result)) if result is not None else None,
             (error or None), started, finished, run_uid],
        )


def get(actor: Principal, run_uid: str) -> dict[str, Any]:
    _authorize(actor)
    run = _run_row(run_uid)
    steps = fetch_all(
        "SELECT step, position, status, attempts, result, error, started_at, finished_at "
        "FROM provisioning_steps WHERE run_id = %s ORDER BY position", [run["id"]])
    items = fetch_all(
        "SELECT item_key, status, error_code, error, result FROM provisioning_items "
        "WHERE run_id = %s ORDER BY position LIMIT 500", [run["id"]])
    run.pop("id", None)
    return to_jsonable({**run, "steps": [dict(r) for r in steps], "items": [dict(r) for r in items],
                        "resumable": run["status"] in ("pending", "running", "partial", "failed")})


def list_runs(actor: Principal, *, kind: str | None = None, status: str | None = None,
              limit: int = 50) -> list[dict[str, Any]]:
    _authorize(actor)
    where, params = ["true"], []
    if kind:
        where.append("kind = %s")
        params.append(kind)
    if status:
        where.append("status = %s")
        params.append(status)
    rows = fetch_all(
        f"SELECT {_RUN_COLS} FROM provisioning_runs WHERE {' AND '.join(where)} "
        f"ORDER BY created_at DESC LIMIT %s", [*params, min(max(limit, 1), 200)])
    out = []
    for row in rows:
        item = dict(row)
        run_id = item.pop("id")
        states = _step_states(run_id)
        item["step_summary"] = {"total": len(states),
                                "succeeded": sum(1 for v in states.values() if v == "succeeded"),
                                "failed": sum(1 for v in states.values() if v == "failed")}
        out.append(item)
    return to_jsonable(out)
