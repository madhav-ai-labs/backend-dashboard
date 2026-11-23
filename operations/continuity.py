"""What we promise, whether we met it, and what we have a copy of.

    continuity.objectives()                 every promise, measured now
    continuity.set_objective(actor, …)       record one — only if it is measurable
    continuity.record_backup(actor, …)       a copy was taken
    continuity.record_restore(actor, …)      and somebody restored it
    continuity.measure_all(cur)              the maintenance pass, for the trend

## The two halves are different in kind, on purpose

**An objective is measured.** `set_objective` accepts only the three metrics
this system can actually compute from the job records it already keeps, and the
database agrees (`objective_metric_is_measurable`). So there is no way to write
down a promise nobody can check — which is the guarantee, and it is worth more
than any number on a page.

Below `minimum_samples` the answer is "not enough data", not a figure. A
hundred per cent success rate over three jobs is not a measurement, and showing
it as one is how a dashboard starts lying.

**A backup is a register.** Nothing in this repository takes a copy of
anything. A `backup_records` row is somebody, or real infrastructure through
the API, saying a copy was taken — and every row says which of those it was,
because a figure entered by hand and a figure reported by a backup system are
worth different amounts.

With an empty register, "how much data would we lose" answers **not known**.
Not zero, not the target, not a dash that a reader will take for zero: the word.
`summary()` is written so that the no-records case is the first thing it says.

## Why there is no recovery time objective column

A recovery time target with no restore behind it is a hope. What can be known
is how long a restore actually took, which is why `restore_tests` records a
duration and this module reports the longest and the most recent rather than a
promise.
"""
from __future__ import annotations

import logging
from typing import Any

from Backend.authz import audit as authz_audit
from Backend.authz.principal import Principal
from Backend.db import fetch_all, fetch_one, table_exists
from Backend.governance import sensitive
from Backend.operations import OperationsError

log = logging.getLogger(__name__)

COMPARISONS = ("at_least", "at_most")

#: The only metrics an objective may name, each with the query that measures
#: it. Adding one means writing its measurement first, which is the right
#: order — and `service_objectives` has the same list as a CHECK, so the
#: database refuses an unmeasurable promise even from psql.
METRICS: dict[str, dict[str, str]] = {
    "job_success_rate": {
        "unit": "percent",
        "describes": "The share of finished jobs that succeeded.",
        "measures": "orch_jobs: succeeded over all finished, in the window.",
    },
    "job_latency_p95_seconds": {
        "unit": "seconds",
        "describes": "How long the slowest twentieth of jobs took to run.",
        "measures": "orch_jobs: p95 of finished_at minus started_at, in the window.",
    },
    "queue_wait_p95_seconds": {
        "unit": "seconds",
        "describes": "How long the slowest twentieth of jobs waited before starting.",
        "measures": "orch_jobs: p95 of started_at minus queued_at, in the window.",
    },
}


def available() -> bool:
    return table_exists("service_objectives")


def _require_tables(actor=None, capability: str | None = None) -> None:
    """Refuse on permission before saying anything about the deployment.

    The capability goes first deliberately: a 501 naming an unapplied schema
    file is information about this deployment, and somebody with no permission
    to act should not be told it. `sensitive.perform` applies the same order
    internally; this keeps it when a handler has to answer before reaching it.
    """
    if actor is not None and capability:
        sensitive.gate(actor, capability)
    if not available():
        raise OperationsError(
            "not_configured",
            "Continuity needs schema/platform_continuity.sql, which is not applied on this "
            "deployment.", status=501)


# ---------------------------------------------------------------------------
# Measuring
# ---------------------------------------------------------------------------

def measure(metric: str, *, operation: str | None, window_days: int,
            minimum_samples: int) -> dict[str, Any]:
    """Measure one metric now. Returns the value, or None with a reason.

    `None` and zero are different answers and the difference is load-bearing:
    zero means it was measured and was zero, and None means there was not
    enough to measure.
    """
    if metric not in METRICS:
        raise OperationsError("invalid", f"'{metric}' is not a metric this system can measure.")
    scope = "AND operation = %s" if operation else ""
    params: list[Any] = [window_days]
    if operation:
        params.append(operation)

    if metric == "job_success_rate":
        row = fetch_one(
            f"""
            SELECT count(*) AS samples,
                   count(*) FILTER (WHERE status = 'succeeded') AS good
              FROM orch_jobs
             WHERE finished_at > NOW() - make_interval(days => %s)
               AND status NOT IN ('created', 'queued', 'running', 'retrying', 'committing',
                                  'cancelled')
               {scope}
            """,
            params) or {}
        samples = int(row.get("samples") or 0)
        if samples < minimum_samples:
            return {"value": None, "sample_size": samples,
                    "reason": f"{samples} finished jobs in the window; {minimum_samples} needed."}
        return {"value": round(100.0 * int(row["good"]) / samples, 3), "sample_size": samples,
                "reason": None}

    column = ("EXTRACT(EPOCH FROM (finished_at - started_at))"
              if metric == "job_latency_p95_seconds"
              else "EXTRACT(EPOCH FROM (started_at - COALESCE(queued_at, created_at)))")
    filter_clause = ("finished_at IS NOT NULL AND started_at IS NOT NULL"
                     if metric == "job_latency_p95_seconds"
                     else "started_at IS NOT NULL")
    row = fetch_one(
        f"""
        SELECT count(*) FILTER (WHERE {filter_clause}) AS samples,
               percentile_cont(0.95) WITHIN GROUP (ORDER BY {column})
                   FILTER (WHERE {filter_clause}) AS p95
          FROM orch_jobs
         WHERE created_at > NOW() - make_interval(days => %s) {scope}
        """,
        params) or {}
    samples = int(row.get("samples") or 0)
    if samples < minimum_samples or row.get("p95") is None:
        return {"value": None, "sample_size": samples,
                "reason": f"{samples} measurable jobs in the window; {minimum_samples} needed."}
    return {"value": round(float(row["p95"]), 3), "sample_size": samples, "reason": None}


def _met(value: float | None, target: float, comparison: str) -> bool | None:
    if value is None:
        return None
    return value >= target if comparison == "at_least" else value <= target


def objectives() -> dict[str, Any]:
    """Every objective, measured now, with its last recorded measurement."""
    if not available():
        return {"configured": False, "metrics": METRICS, "results": []}
    rows = fetch_all(
        "SELECT id, objective_uid::text AS uid, name, metric, operation, target, comparison, "
        "window_days, minimum_samples, enabled, notes, created_at FROM service_objectives "
        "ORDER BY metric, COALESCE(operation, '')")
    out = []
    for row in rows:
        found = measure(row["metric"], operation=row["operation"],
                        window_days=int(row["window_days"]),
                        minimum_samples=int(row["minimum_samples"]))
        previous = fetch_one(
            "SELECT value, sample_size, met, measured_at FROM objective_measurements "
            "WHERE objective_id = %s ORDER BY measured_at DESC LIMIT 1", [row["id"]])
        out.append({
            **{k: v for k, v in row.items() if k != "id"},
            "target": float(row["target"]),
            "unit": METRICS[row["metric"]]["unit"],
            "measures": METRICS[row["metric"]]["measures"],
            "value": found["value"],
            "sample_size": found["sample_size"],
            # The whole point. Not met, met, or "there is not enough to say".
            "met": _met(found["value"], float(row["target"]), row["comparison"]),
            "not_measurable_because": found["reason"],
            "last_recorded": dict(previous) if previous else None,
        })
    return {"configured": True, "metrics": METRICS, "results": out}


def measure_all(cur) -> dict[str, Any]:
    """Record one measurement per objective, so a trend exists.

    The maintenance pass. Measuring on read is always current and can never
    answer "did we meet it last month", which is the question an objective is
    written for.
    """
    if not available():
        return {"skipped": "not_installed"}
    cur.execute("SELECT id, metric, operation, target, comparison, window_days, minimum_samples "
                "FROM service_objectives WHERE enabled")
    rows = [dict(r) for r in cur.fetchall()]
    written = unmeasurable = 0
    for row in rows:
        found = measure(row["metric"], operation=row["operation"],
                        window_days=int(row["window_days"]),
                        minimum_samples=int(row["minimum_samples"]))
        met = _met(found["value"], float(row["target"]), row["comparison"])
        if found["value"] is None:
            unmeasurable += 1
        cur.execute(
            "INSERT INTO objective_measurements (objective_id, value, sample_size, met, window_days) "
            "VALUES (%s, %s, %s, %s, %s)",
            [row["id"], found["value"], found["sample_size"], met, row["window_days"]])
        written += 1
    return {"objectives": len(rows), "measurements": written, "not_measurable": unmeasurable}


# ---------------------------------------------------------------------------
# Writing
# ---------------------------------------------------------------------------

def set_objective(actor: Principal, *, name: str, metric: str, target: float,
                  comparison: str, operation: str | None = None, window_days: int = 30,
                  minimum_samples: int = 20, notes: str | None = None,
                  enabled: bool = True) -> dict[str, Any]:
    """Record a promise about the service — only one that can be checked."""
    _require_tables(actor, "platform.continuity.record")
    name = (name or "").strip()
    if len(name) < 8:
        raise OperationsError("invalid", "Give the objective a name somebody else would recognise.")
    if metric not in METRICS:
        raise OperationsError(
            "invalid",
            f"'{metric}' is not something this system measures. It measures "
            f"{', '.join(sorted(METRICS))}. An objective over anything else would be a promise "
            "nobody could check.")
    if comparison not in COMPARISONS:
        raise OperationsError("invalid", f"Comparison is one of {', '.join(COMPARISONS)}.")
    if not 1 <= int(window_days) <= 90:
        raise OperationsError("invalid", "A window is 1 to 90 days.")
    if float(target) < 0:
        raise OperationsError("invalid", "A target is not negative.")

    with sensitive.perform(actor, "platform.continuity.record", action="continuity.set_objective",
                           payload={"metric": metric, "operation": operation or ""},
                           reason=f"Objective recorded: {name}"[:200],
                           impact="Records a measurable promise. Changes nothing about the service.",
                           target_type="objective", target_id=name[:60]) as cur:
        cur.execute(
            """
            INSERT INTO service_objectives (name, metric, operation, target, comparison,
                                            window_days, minimum_samples, notes, enabled, created_by)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (metric, COALESCE(operation, '*')) DO UPDATE
                SET name = EXCLUDED.name, target = EXCLUDED.target,
                    comparison = EXCLUDED.comparison, window_days = EXCLUDED.window_days,
                    minimum_samples = EXCLUDED.minimum_samples, notes = EXCLUDED.notes,
                    enabled = EXCLUDED.enabled, updated_at = NOW()
            RETURNING objective_uid::text AS uid
            """,
            [name, metric, operation, target, comparison, int(window_days), int(minimum_samples),
             notes, enabled, actor.user_id])
        row = cur.fetchone()
        authz_audit.change(cur, actor, "PLATFORM_OBJECTIVE_SET", organization_id=_platform_org(),
                           resource_type="objective", resource_id=row["uid"],
                           action="platform.continuity.record",
                           new={"metric": metric, "target": float(target),
                                "comparison": comparison, "operation": operation})
    found = measure(metric, operation=operation, window_days=int(window_days),
                    minimum_samples=int(minimum_samples))
    return {"uid": row["uid"], "metric": metric, "target": float(target),
            "value": found["value"], "met": _met(found["value"], float(target), comparison),
            "not_measurable_because": found["reason"]}


def record_backup(actor: Principal, *, target: str, status: str, started_at: str,
                  finished_at: str | None = None, size_bytes: int | None = None,
                  location_note: str | None = None, notes: str | None = None,
                  source: str = "manual") -> dict[str, Any]:
    """Record that a copy was taken.

    Nothing in this repository takes one, so this is either a person writing
    down what happened or real infrastructure reporting through the API. The row
    says which, because the two are worth different amounts.
    """
    _require_tables(actor, "platform.continuity.record")
    if target not in ("database", "storage", "other"):
        raise OperationsError("invalid", "Target is database, storage or other.")
    if status not in ("succeeded", "failed", "partial"):
        raise OperationsError("invalid", "Status is succeeded, failed or partial.")
    if status == "succeeded" and not finished_at:
        raise OperationsError(
            "invalid",
            "A backup that succeeded finished. Give the time it finished, or record it as partial.")
    if source not in ("manual", "api"):
        raise OperationsError("invalid", "Source is manual or api.")

    with sensitive.perform(actor, "platform.continuity.record", action="continuity.record_backup",
                           payload={"target": target, "status": status, "started_at": started_at},
                           reason=f"Backup recorded: {target} {status}",
                           impact="Records that a copy was taken. Takes no copy.",
                           target_type="backup", target_id=target) as cur:
        cur.execute(
            """
            INSERT INTO backup_records (target, status, started_at, finished_at, size_bytes,
                                        location_note, source, recorded_by, notes)
            VALUES (%s, %s, %s::timestamptz, %s::timestamptz, %s, %s, %s, %s, %s)
            RETURNING backup_uid::text AS uid
            """,
            [target, status, started_at, finished_at, size_bytes, location_note, source,
             actor.user_id, notes])
        row = cur.fetchone()
        authz_audit.change(cur, actor, "PLATFORM_BACKUP_RECORDED",
                           organization_id=_platform_org(), resource_type="backup",
                           resource_id=row["uid"], action="platform.continuity.record",
                           new={"target": target, "status": status, "source": source})
    return {"uid": row["uid"], "target": target, "status": status, "source": source}


def record_restore(actor: Principal, *, performed_at: str, outcome: str,
                   backup_uid: str | None = None, duration_minutes: int | None = None,
                   data_loss_note: str | None = None, restored_to: str | None = None,
                   notes: str | None = None, password: str | None = None,
                   totp: str | None = None) -> dict[str, Any]:
    """Record that somebody restored a copy, and what happened.

    `platform.backups.verify` — which needs step-up and a second person's
    approval, because this is the record a recovery claim rests on and an
    unverified claim about recovery is the most expensive kind of wrong.
    """
    _require_tables(actor, "platform.backups.verify")
    if outcome not in ("succeeded", "failed", "partial"):
        raise OperationsError("invalid", "Outcome is succeeded, failed or partial.")
    if outcome != "succeeded" and len((notes or "").strip()) < 10:
        raise OperationsError(
            "invalid",
            "Say what went wrong, in at least 10 characters. A failed restore test is the most "
            "useful record here and the least useful without its findings.")

    with sensitive.perform(actor, "platform.backups.verify", action="continuity.record_restore",
                           # Every decided fact, not two of them.
                           #
                           # The payload was `{performed_at, outcome}`, so an
                           # approver agreed to "a restore test succeeded on
                           # this date" and the requester could then submit any
                           # backup uid, any duration, any data-loss note and
                           # any findings against that same approval — the
                           # payload hash still matched. This is the recovery
                           # claim the capability exists to protect, and
                           # `sensitive.py` says the payload must be the
                           # decided facts of the action.
                           payload={"performed_at": performed_at, "outcome": outcome,
                                    "backup_uid": backup_uid,
                                    "duration_minutes": duration_minutes,
                                    "data_loss_note": data_loss_note,
                                    "notes": notes, "restored_to": restored_to},
                           reason=f"Restore test recorded: {outcome}",
                           impact="Records the result of a restore test. Restores nothing.",
                           target_type="restore_test", target_id=performed_at[:40],
                           risk="normal", password=password, totp=totp) as cur:
        cur.execute(
            """
            INSERT INTO restore_tests (backup_uid, performed_at, outcome, duration_minutes,
                                       data_loss_note, restored_to, performed_by, notes)
            VALUES (%s::uuid, %s::timestamptz, %s, %s, %s, %s, %s, %s)
            RETURNING test_uid::text AS uid
            """,
            [backup_uid, performed_at, outcome, duration_minutes, data_loss_note, restored_to,
             actor.user_id, notes])
        row = cur.fetchone()
        authz_audit.change(cur, actor, "PLATFORM_RESTORE_TEST_RECORDED",
                           organization_id=_platform_org(), resource_type="restore_test",
                           resource_id=row["uid"], action="platform.backups.verify",
                           new={"outcome": outcome, "duration_minutes": duration_minutes})
    return {"uid": row["uid"], "outcome": outcome}


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------

def summary() -> dict[str, Any]:
    """The continuity picture, written so the empty case is the first thing said.

    `backups.recorded` is false on a deployment where nobody has entered
    anything, and then every figure below it is `None` with a sentence saying
    why. There is no default, no zero and no dash that a reader could take for
    a measurement.
    """
    if not available():
        return {
            "configured": False,
            "note": "schema/platform_continuity.sql is not applied, so nothing has been recorded "
                    "and nothing can be.",
            "objectives": {"configured": False, "results": []},
            "backups": _no_backups("the continuity tables are not installed"),
            "restores": {"recorded": False, "tests": []},
        }
    return {
        "configured": True,
        "objectives": objectives(),
        "backups": _backups(),
        "restores": _restores(),
        "infrastructure_note":
            "Nothing in this deployment takes a backup. Every row in the register was entered by "
            "a person or reported by infrastructure through the API, and each row says which.",
    }


def _no_backups(why: str) -> dict[str, Any]:
    return {
        "recorded": False,
        "targets": [],
        # Each of these is None and says why, rather than reading as zero.
        "last_successful_at": None,
        "hours_since_last_successful": None,
        "why_not_known": why,
    }


def _backups() -> dict[str, Any]:
    rows = fetch_all(
        """
        SELECT target,
               count(*) AS records,
               count(*) FILTER (WHERE status = 'succeeded') AS succeeded,
               count(*) FILTER (WHERE status <> 'succeeded') AS unsuccessful,
               max(finished_at) FILTER (WHERE status = 'succeeded') AS last_successful_at,
               count(*) FILTER (WHERE source = 'api') AS reported_by_infrastructure
          FROM backup_records GROUP BY target ORDER BY target
        """)
    if not rows:
        return _no_backups("no backup has been recorded on this deployment")
    newest = max((r["last_successful_at"] for r in rows if r["last_successful_at"]), default=None)
    hours = None
    if newest is not None:
        from datetime import datetime, timezone

        hours = round((datetime.now(timezone.utc) - newest).total_seconds() / 3600.0, 2)
    return {
        "recorded": True,
        "targets": [dict(r) for r in rows],
        "last_successful_at": newest,
        # The honest form of a recovery point: how long since the last copy
        # somebody recorded. Derived from the register and from nothing else.
        "hours_since_last_successful": hours,
        "why_not_known": None if newest is not None
                         else "records exist, but none of them is a successful backup",
    }


def _restores() -> dict[str, Any]:
    rows = fetch_all(
        "SELECT r.test_uid::text AS uid, r.backup_uid::text AS backup_uid, r.performed_at, "
        "r.outcome, r.duration_minutes, r.data_loss_note, r.restored_to, r.notes, "
        "u.email AS performed_by FROM restore_tests r "
        "LEFT JOIN app_users u ON u.id = r.performed_by ORDER BY r.performed_at DESC LIMIT 50")
    if not rows:
        return {"recorded": False, "tests": [],
                "note": "No restore has been tested. A backup nobody has restored is a hypothesis."}
    durations = [int(r["duration_minutes"]) for r in rows if r["duration_minutes"] is not None]
    return {
        "recorded": True,
        "tests": [dict(r) for r in rows],
        "last_successful_at": next((r["performed_at"] for r in rows
                                    if r["outcome"] == "succeeded"), None),
        # Measured, not promised: the longest restore anybody actually did.
        "longest_minutes": max(durations) if durations else None,
        "shortest_minutes": min(durations) if durations else None,
        "note": "These are measurements of restores that happened, not a recovery time target. A "
                "target with no restore behind it is a hope.",
    }


def _platform_org() -> int | None:
    try:
        from Backend.authz.contexts import platform_context_id

        return platform_context_id()
    except Exception:  # noqa: BLE001 - an audit row with no tenant is still written
        return None
