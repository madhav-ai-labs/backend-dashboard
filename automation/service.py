"""The clock's record, its one control, and running a step by hand.

## What was actually missing

Not an engine. `orchestration/maintenance.py` already runs fourteen named
steps under an advisory lock, and `run_once()` returned a summary to whoever
called it and **persisted nothing**. So nobody could answer "did the retention
sweep run last night", "has the privacy step ever failed", or "what did it do".
A step that threw was logged and swallowed; the error reached a log file and no
screen. For steps whose failure means customer content outlives its retention
window, that is the gap worth closing.

`record_pass()` is called by the clock and writes one row per step. Everything
else here reads those rows.

## There is no rule language, and there will not be one

An automation is a function in `maintenance.STEPS`. This module cannot define
one, schedule one differently, or compose conditions and actions. A rule engine
authored through an admin screen is arbitrary code execution with a nicer name,
and that is on the list of things this product does not offer.

## The one control is real

A step can be turned off, by somebody who has to say why, and `run_once()`
reads it on every pass. That makes it a control rather than a display — but it
is also the dangerous direction, because turning off `retention` or `exports`
quietly stops a promise being kept. So disabling is audited, the reason has a
floor, and `overview()` reports a disabled step as a finding rather than as a
tidy "off".

## Running a step by hand

`platform.automation.run` carries step-up **and** a second person, and both
were set before this module existed. Running `exports` or `deletions` early
destroys things on purpose; that deserves two people, and a read-only step
deserves the same treatment because the capability cannot tell them apart at
the moment of asking.
"""
from __future__ import annotations

import json
import logging
import time
import uuid
from typing import Any

from Backend.authz import audit as authz_audit, settings as platform_settings
from Backend.authz.principal import Principal
from Backend.automation import AutomationError
from Backend.db import as_jsonb, db_cursor, fetch_all, fetch_one, table_exists
from Backend.governance import sensitive

log = logging.getLogger("madhav.automation")

TABLES = ("automation_runs", "automation_controls")
DEFAULT_LATE_AFTER_HOURS = 36


def available() -> bool:
    return all(table_exists(t) for t in TABLES)


def _require(actor: Principal, capability: str) -> None:
    sensitive.gate(actor, capability)
    if not available():
        raise AutomationError(
            "not_configured",
            "The automation record is not installed on this deployment. "
            "Apply Backend/schema/platform_automation.sql.", status=501)


def _platform_org() -> int | None:
    try:
        from Backend.authz.contexts import platform_context_id

        return platform_context_id()
    except Exception:  # noqa: BLE001
        return None


def late_after_hours() -> int:
    return platform_settings.get_int("automation.late_after_hours", DEFAULT_LATE_AFTER_HOURS)


# ---------------------------------------------------------------------------
# Called by the clock
# ---------------------------------------------------------------------------

def disabled_steps() -> set[str]:
    """Steps somebody has turned off. Empty when the table is not installed.

    Read by `maintenance.run_once()` on every pass, so this is the control
    actually taking effect rather than a recorded preference.
    """
    if not table_exists("automation_controls"):
        return set()
    try:
        return {r["step"] for r in fetch_all(
            "SELECT step FROM automation_controls WHERE enabled = FALSE")}
    except Exception as exc:  # noqa: BLE001 - the clock must run regardless
        log.warning("could not read automation controls: %s", type(exc).__name__)
        return set()


def record_pass(pass_uid: str, results: list[dict[str, Any]]) -> int:
    """Write down what one maintenance pass did, one row per step.

    Best-effort on purpose: failing to record a pass must not fail the pass.
    The clock's own work has already happened and committed by the time this
    is called, and losing the record of it is strictly better than undoing it.
    """
    if not available():
        return 0
    written = 0
    try:
        with db_cursor(commit=True) as cur:
            for item in results:
                cur.execute(
                    """
                    INSERT INTO automation_runs
                        (step, pass_uid, trigger, actor_id, outcome, summary, error_type,
                         started_at, finished_at, duration_ms)
                    VALUES (%s, %s, %s, %s, %s, %s, %s,
                            NOW() - make_interval(secs => %s), NOW(), %s)
                    """,
                    [item["step"], pass_uid, item.get("trigger", "schedule"),
                     item.get("actor_id"), item["outcome"],
                     as_jsonb(_safe_summary(item.get("summary"))), item.get("error_type"),
                     (item.get("duration_ms") or 0) / 1000.0, item.get("duration_ms")])
                written += 1
    except Exception as exc:  # noqa: BLE001
        log.warning("could not record a maintenance pass: %s", type(exc).__name__)
    return written


def _safe_summary(summary: Any) -> dict[str, Any] | None:
    """A step's return value, reduced to something safe to show on a screen.

    Steps return counts and names. This guards the boundary anyway, because
    these rows are read by a staff surface and a future step could return
    something larger: anything that is not a JSON scalar, list of scalars or
    shallow mapping is replaced by a note about its shape rather than stored.
    """
    if summary is None:
        return None
    if not isinstance(summary, dict):
        return {"value": _scalar(summary)}
    out: dict[str, Any] = {}
    for key, value in list(summary.items())[:40]:
        out[str(key)[:60]] = _scalar(value)
    return out


def _scalar(value: Any) -> Any:
    if isinstance(value, (bool, int, float)) or value is None:
        return value
    if isinstance(value, str):
        return value[:300]
    if isinstance(value, (list, tuple)):
        return [_scalar(v) for v in list(value)[:20]]
    if isinstance(value, dict):
        return {str(k)[:60]: _scalar(v) for k, v in list(value.items())[:20]}
    try:
        return json.loads(json.dumps(value, default=str))
    except Exception:  # noqa: BLE001
        return {"omitted": type(value).__name__}


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------

#: Every state a step can be reported in, worst first. `ok` is last because it
#: is the only one nobody needs to act on.
STATES = ("failing", "disabled", "never", "late", "ok")


def classify(run: dict[str, Any] | None, *, enabled: bool, cutoff: Any) -> str:
    """What to call a step, given its latest run.

    Separate from `overview()` and pure, because the live table is written to
    by every process running a clock — including a development server sitting
    beside a test run — so the only way to assert this ordering is to ask it
    directly. `automation_check` does exactly that.

    The order matters and is not alphabetical: a disabled step outranks a
    missing run, because somebody chose it; a failure outranks everything,
    because it is the only state where the system tried and could not.
    """
    if run is not None and run.get("outcome") == "error":
        return "failing"
    if not enabled:
        return "disabled"
    if run is None:
        # Not "ok". These tables may have been applied after the clock last
        # ticked, and "no news" must never read as "fine".
        return "never"
    if cutoff is not None and run["started_at"] < cutoff:
        return "late"
    return "ok"


def overview() -> dict[str, Any]:
    """Every step, when it last ran, and whether anything is wrong.

    A step with no run at all is reported as `never` rather than as healthy:
    the tables may have been applied after the clock last ticked, and "no news"
    must not read as "fine".
    """
    from Backend.automation import catalog

    described = catalog.as_dicts()
    drift = catalog.check()
    if not available():
        return {
            "configured": False,
            "why": "The automation record is not installed, so there is no history of what "
                   "ran. Apply Backend/schema/platform_automation.sql. The clock itself is "
                   "unaffected and keeps running.",
            "steps": described,
            "drift": drift,
            "disabled": sorted(disabled_steps()),
        }

    last = {r["step"]: dict(r) for r in fetch_all(
        """
        SELECT DISTINCT ON (step) step, outcome, error_type, summary, started_at,
                                  finished_at, duration_ms, trigger
          FROM automation_runs ORDER BY step, started_at DESC
        """)}
    failures = {r["step"]: int(r["n"]) for r in fetch_all(
        "SELECT step, count(*) AS n FROM automation_runs "
        "WHERE outcome = 'error' AND started_at > NOW() - INTERVAL '7 days' GROUP BY step")}
    controls = {r["step"]: dict(r) for r in fetch_all(
        "SELECT step, enabled, reason, changed_at FROM automation_controls")}

    hours = late_after_hours()
    cutoff = fetch_one("SELECT NOW() - make_interval(hours => %s) AS cutoff", [hours])["cutoff"]

    steps: list[dict[str, Any]] = []
    for step in described:
        name = step["name"]
        run = last.get(name)
        control = controls.get(name, {})
        enabled = bool(control.get("enabled", True))
        state = classify(run, enabled=enabled, cutoff=cutoff)
        steps.append({
            **step,
            "enabled": enabled,
            "disabled_reason": control.get("reason"),
            "state": state,
            "last_run_at": run["started_at"] if run else None,
            "last_outcome": run["outcome"] if run else None,
            "last_error_type": run["error_type"] if run else None,
            "last_summary": run["summary"] if run else None,
            "last_duration_ms": run["duration_ms"] if run else None,
            "failures_7d": failures.get(name, 0),
        })

    concerning = [s for s in steps if s["state"] != "ok"]
    return {
        "configured": True,
        "steps": steps,
        "needs_attention": [{"name": s["name"], "state": s["state"],
                             "if_it_stops": s["if_it_stops"]} for s in concerning],
        "late_after_hours": hours,
        "drift": drift,
        "note": "An automation is a named step in `orchestration/maintenance.py`, declared in "
                "code. There is no way to define one here, and no condition or action "
                "language: a rule engine authored from an admin screen is arbitrary code "
                "execution under another name. A step with no recorded run is reported as "
                "`never`, not as healthy.",
    }


def runs(*, step: str | None = None, outcome: str | None = None,
         limit: int = 100) -> list[dict[str, Any]]:
    if not available():
        return []
    where, params = ["1 = 1"], []
    if step:
        where.append("r.step = %s")
        params.append(step)
    if outcome:
        where.append("r.outcome = %s")
        params.append(outcome)
    params.append(limit)
    return [dict(r) for r in fetch_all(
        f"""
        SELECT r.run_uid::text AS uid, r.step, r.pass_uid::text AS pass_uid, r.trigger,
               r.outcome, r.error_type, r.summary, r.started_at, r.finished_at,
               r.duration_ms, u.email AS actor
          FROM automation_runs r
          LEFT JOIN app_users u ON u.id = r.actor_id
         WHERE {' AND '.join(where)}
         ORDER BY r.started_at DESC
         LIMIT %s
        """, params)]


def passes(limit: int = 20) -> list[dict[str, Any]]:
    """Recent passes, each as one line. This is the "did the clock tick" view."""
    if not available():
        return []
    return [dict(r) for r in fetch_all(
        """
        SELECT pass_uid::text AS pass_uid, min(started_at) AS started_at,
               max(finished_at) AS finished_at, count(*) AS steps,
               count(*) FILTER (WHERE outcome = 'error') AS errors,
               count(*) FILTER (WHERE outcome = 'disabled') AS disabled,
               max(trigger) AS trigger
          FROM automation_runs
         GROUP BY pass_uid
         ORDER BY min(started_at) DESC
         LIMIT %s
        """, [limit])]


# ---------------------------------------------------------------------------
# Writing
# ---------------------------------------------------------------------------

def set_enabled(actor: Principal, step: str, *, enabled: bool, reason: str) -> dict[str, Any]:
    """Turn a step off, or back on. Off needs a reason, and it is audited.

    This is the dangerous direction. Turning off `retention` or `exports` stops
    a promise being kept, with nothing failing to draw attention — so
    `overview()` reports a disabled step as something needing attention rather
    than as a tidy "off".
    """
    _require(actor, "platform.automation.manage")
    from Backend.automation import catalog

    if step not in catalog.BY_NAME:
        raise AutomationError("not_found",
                              f"No such step. The clock runs: "
                              f"{', '.join(catalog.BY_NAME)}.", status=404)
    reason = (reason or "").strip()
    if not enabled and len(reason) < 10:
        raise AutomationError(
            "invalid",
            "Say why in at least 10 characters. A sweep that is off for a forgotten reason "
            "is how a retention obligation quietly stops being met.")

    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            INSERT INTO automation_controls (step, enabled, reason, changed_by, changed_at)
            VALUES (%s, %s, %s, %s, NOW())
            ON CONFLICT (step) DO UPDATE
                SET enabled = EXCLUDED.enabled, reason = EXCLUDED.reason,
                    changed_by = EXCLUDED.changed_by, changed_at = NOW()
            RETURNING step, enabled
            """,
            [step, enabled, reason or None, actor.user_id])
        row = cur.fetchone()
        authz_audit.change(
            cur, actor,
            "PLATFORM_AUTOMATION_ENABLED" if enabled else "PLATFORM_AUTOMATION_DISABLED",
            organization_id=_platform_org(), resource_type="automation_step",
            resource_id=step, action="platform.automation.manage", reason=reason or None,
            previous={"enabled": not enabled}, new={"enabled": enabled})
    return {"step": row["step"], "enabled": row["enabled"],
            "effect": "The clock reads this on its next pass."}


def run_now(actor: Principal, step: str, *, reason: str, impact: str = "",
            password: str | None = None, totp: str | None = None) -> dict[str, Any]:
    """Run one step immediately, outside the clock.

    `platform.automation.run` carries step-up and a second person. Running
    `deletions` or `exports` early destroys things on purpose, and the
    capability cannot tell a destructive step from a read-only one at the
    moment somebody asks — so both are treated as the destructive case.

    The step runs **outside** `sensitive.perform`'s transaction, deliberately:
    these steps open and commit their own transactions, and wrapping them in
    another would either deadlock against their advisory locks or make a long
    sweep hold one transaction open for its whole duration.
    """
    from Backend.automation import catalog
    from Backend.orchestration import maintenance

    if step not in catalog.BY_NAME:
        sensitive.gate(actor, "platform.automation.run")
        raise AutomationError("not_found",
                              f"No such step. The clock runs: "
                              f"{', '.join(catalog.BY_NAME)}.", status=404)
    described = catalog.BY_NAME[step]

    # Capability, approval and step-up, all through the one door. The body is
    # empty on purpose: the approval and the step-up proof are consumed here,
    # and the work happens after this block commits them.
    with sensitive.perform(
            actor, "platform.automation.run",
            action="automation.run", payload={"step": step},
            reason=reason, impact=impact or f"Runs {step} now. {described.what}",
            target_type="automation_step", target_id=step,
            password=password, totp=totp):
        pass

    function = dict(maintenance.STEPS).get(step)
    if function is None:  # pragma: no cover - catalog.check() fails first
        raise AutomationError("not_found", "That step is not on the clock.", status=404)

    # Under the clock's own lock, not beside it.
    #
    # `run_once` holds `madhav:maintenance` for a whole pass so two passes never
    # overlap. Calling a step directly took no lock at all, so a manual run of
    # `deletions`, `accounts` or `exports` could run *concurrently with a
    # scheduled pass running the same step* — two walks removing the same rows,
    # against the single-flight guarantee the clock advertises. Transaction-
    # scoped, so it is released however this ends, including a crash.
    pass_uid = str(uuid.uuid4())
    started = time.monotonic()
    with db_cursor(commit=True) as lock:
        lock.execute("SELECT pg_try_advisory_xact_lock(hashtext(%s)) AS held",
                     [maintenance.LOCK_KEY])
        if not lock.fetchone()["held"]:
            raise AutomationError(
                "clock_busy",
                "A maintenance pass is running right now. This step would overlap it, so it "
                "has not been started — try again in a moment.", status=409)
        try:
            summary = function()
            outcome, error_type = "ok", None
        except Exception as exc:  # noqa: BLE001 - recorded, then re-raised shape
            summary, outcome, error_type = None, "error", type(exc).__name__
            log.error("manual run of %s failed: %s", step, type(exc).__name__, exc_info=exc)
    duration_ms = int((time.monotonic() - started) * 1000)

    record_pass(pass_uid, [{
        "step": step, "trigger": "manual", "actor_id": actor.user_id,
        "outcome": outcome, "summary": summary, "error_type": error_type,
        "duration_ms": duration_ms,
    }])

    with db_cursor(commit=True) as cur:
        authz_audit.change(cur, actor, "PLATFORM_AUTOMATION_RAN",
                           organization_id=_platform_org(),
                           resource_type="automation_step", resource_id=step,
                           action="platform.automation.run", reason=reason,
                           new={"outcome": outcome, "duration_ms": duration_ms,
                                "error_type": error_type})

    return {"step": step, "outcome": outcome, "error_type": error_type,
            "duration_ms": duration_ms, "summary": _safe_summary(summary),
            "pass_uid": pass_uid,
            "note": "The error type is recorded without its text: an exception's message can "
                    "carry whatever was being processed, and this is read on a screen."}
