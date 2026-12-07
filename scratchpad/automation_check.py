"""The clock records what it did, and a step that is off is really off.

    Backend/.venv/Scripts/python.exe Backend/scratchpad/automation_check.py

`orchestration/maintenance.py` has run fourteen named steps under an advisory
lock for as long as this system has had a clock, and `run_once()` persisted
nothing: the summary went to whoever called it, and a step that threw was
logged and swallowed. This suite covers the record that was added, and the one
control that came with it.

What it proves:

* every step on the clock is described, and every description is on the clock —
  drift in either direction fails, so a new step cannot appear on a screen as a
  bare name;
* a pass writes one row per step, and those rows cannot be rewritten;
* a disabled step is **skipped by the clock**, not merely marked — the control
  is real, and disabling needs a reason;
* a step with no recorded run reads as `never`, not as healthy;
* a failing step is reported as failing, with the exception's *type* and not
  its text, because an exception's message can carry what it was processing;
* running a step by hand needs step-up and a second person;
* there is no way, anywhere in the package, to define a step.

Self-cleaning.
"""
from __future__ import annotations

import ast
import os
import re
import sys
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
os.environ.setdefault("ORCHESTRATION_WORKERS_ENABLED", "false")
os.environ.setdefault("HEALING_WORKER_ENABLED", "false")

from authz_fixture import Fixture, Suite  # noqa: E402

from Backend.authz import registry as R  # noqa: E402
from Backend.authz.guard import AccessDenied  # noqa: E402
from Backend.automation import AutomationError, catalog, service  # noqa: E402
from Backend.db import execute, fetch_all, fetch_one, init_pool, table_exists  # noqa: E402
from Backend.orchestration import maintenance  # noqa: E402

BACKEND = Path(__file__).resolve().parents[1]
SCHEMA = BACKEND / "schema" / "platform_automation.sql"
TABLES = ("automation_runs", "automation_controls")


def staff(fx, user, *capabilities: str, role: str = "admin"):
    fx.platform_staff(user, role)
    p = fx.principal(user, user.personal_id)
    object.__setattr__(p, "_grants", frozenset((c, None) for c in capabilities))
    return p


def refused(sql: str, params=None) -> str | None:
    try:
        execute(sql, params or [])
        return None
    except Exception as exc:  # noqa: BLE001
        return str(exc).split("\n")[0]


def main() -> None:  # noqa: C901 - one suite, read top to bottom
    s = Suite("automation")
    fx = Fixture()
    init_pool()
    applied_here = False

    try:
        # -------------------------------------------------------------------
        s.section("there is no way to define an automation here")
        # -------------------------------------------------------------------
        sources = {name: (BACKEND / "automation" / f"{name}.py").read_text(encoding="utf-8")
                   for name in ("catalog", "service", "router", "__init__")}
        joined = "\n".join(sources.values())
        for forbidden in ("eval(", "exec(", "compile(", "__import__",
                          "subprocess", "os.system"):
            s.check(f"nothing in this package reaches {forbidden}",
                    forbidden not in joined, forbidden)
        s.check("no schedule expression is parsed anywhere",
                not re.search(r"\bcron\b|croniter|schedule_expression", joined, re.IGNORECASE))
        s.check("the step list comes from maintenance, not from a table",
                "FROM automation_steps" not in joined
                and "maintenance.STEPS" in sources["catalog"])
        s.check("no module here reads a tenant table",
                not re.search(r"\bworkspace_\w+", joined))

        # -------------------------------------------------------------------
        s.section("every step is described, and every description is a step")
        # -------------------------------------------------------------------
        drift = catalog.check()
        s.check("no step on the clock is undescribed", drift["undescribed"] == [],
                str(drift["undescribed"]))
        s.check("no description names a step that is gone",
                drift["described_but_gone"] == [], str(drift["described_but_gone"]))
        s.check("the described order is the order the clock runs them in",
                drift["out_of_order"] == [], str(drift["out_of_order"]))
        # A tripwire, not a property: the three checks above already prove the
        # two lists agree in both directions and in order. This one exists so
        # that *adding* a step is a deliberate act somebody comes here and
        # acknowledges. Was fourteen; the three client-communication steps
        # (client_events, client_deliveries, outbound_delivery) made seventeen,
        # and `webhook_delivery` makes eighteen.
        s.check("there are eighteen of them", len(catalog.STEPS) == 18,
                str(len(catalog.STEPS)))
        for step in catalog.STEPS:
            s.check(f"{step.name} says what happens if it stops",
                    len(step.if_it_stops) > 40)
        s.check("the steps that destroy things are marked as writing",
                all(catalog.BY_NAME[n].writes
                    for n in ("deletions", "retention", "exports", "job_records")))

        # -------------------------------------------------------------------
        s.section("the permission is checked before the deployment is described")
        # -------------------------------------------------------------------
        nobody = staff(fx, fx.user("auto-nobody"), "platform.admin.view")
        for label, call in (
            ("disabling a step", lambda: service.set_enabled(
                nobody, "retention", enabled=False, reason="Trying without permission.")),
            ("running a step", lambda: service.run_now(
                nobody, "privacy", reason="Trying this without any permission at all.")),
            ("running an unknown step", lambda: service.run_now(
                nobody, "no_such_step", reason="Trying this without any permission at all.")),
        ):
            err = Suite.raises(call)
            s.check(f"{label} without permission is refused on permission, not with a 501",
                    isinstance(err, AccessDenied), f"{type(err).__name__}: {err}")

        s.check("running a step needs step-up and a second person",
                "platform.automation.run" in R.PLATFORM_STEP_UP
                and "platform.automation.run" in R.PLATFORM_NEEDS_APPROVAL)
        s.check("…while merely reading the record does not",
                "platform.automation.read" not in R.PLATFORM_ADMIN_CAPABILITIES)
        s.check("…and turning a step off is cheaper than running one",
                "platform.automation.manage" not in R.PLATFORM_NEEDS_APPROVAL)

        # -------------------------------------------------------------------
        if not table_exists("automation_runs"):
            s.section("the schema applies, twice, as the folder requires")
            execute(SCHEMA.read_text(encoding="utf-8"))
            applied_here = True
            s.check("the schema applies", table_exists("automation_runs"))
            execute(SCHEMA.read_text(encoding="utf-8"))
            s.check("…twice", table_exists("automation_controls"))
        else:
            s.section("the schema is already applied, so the real tables are used")
            s.check("tables present", True)

        # -------------------------------------------------------------------
        s.section("the database refuses what Python should never ask")
        # -------------------------------------------------------------------
        s.check("an outcome outside the three is refused",
                refused("INSERT INTO automation_runs (step, pass_uid, outcome) "
                        "VALUES ('retention', gen_random_uuid(), 'maybe')") is not None)
        s.check("an error with no named type is refused",
                refused("INSERT INTO automation_runs (step, pass_uid, outcome) "
                        "VALUES ('retention', gen_random_uuid(), 'error')") is not None)
        s.check("…and a success carrying an error type is refused too",
                refused("INSERT INTO automation_runs (step, pass_uid, outcome, error_type) "
                        "VALUES ('retention', gen_random_uuid(), 'ok', 'ValueError')")
                is not None)
        s.check("a step disabled with no reason is refused",
                refused("INSERT INTO automation_controls (step, enabled) "
                        "VALUES ('retention', FALSE)") is not None)
        s.check("…and a short reason is refused",
                refused("INSERT INTO automation_controls (step, enabled, reason) "
                        "VALUES ('retention', FALSE, 'later')") is not None)

        # -------------------------------------------------------------------
        s.section("a pass is written down, one row per step")
        # -------------------------------------------------------------------
        operator = staff(fx, fx.user("auto-operator"),
                         "platform.automation.read", "platform.automation.manage",
                         "platform.admin.view")

        pass_uid = str(uuid.uuid4())
        written = service.record_pass(pass_uid, [
            {"step": "retention", "outcome": "ok", "summary": {"removed": 3},
             "duration_ms": 120},
            {"step": "exports", "outcome": "error", "error_type": "OperationalError",
             "summary": None, "duration_ms": 40},
            {"step": "privacy", "outcome": "disabled", "summary": None, "duration_ms": 0},
        ])
        s.check("a pass writes one row per step", written == 3, str(written))
        rows = service.runs(step="retention", limit=5)
        s.check("the run is readable", rows and rows[0]["step"] == "retention")
        s.check("…with what the step returned", rows[0]["summary"] == {"removed": 3},
                str(rows[0]["summary"]))
        failed = service.runs(outcome="error", limit=5)
        s.check("a failure records the exception's type",
                failed and failed[0]["error_type"] == "OperationalError")
        s.check("…and not its text, because that can carry what it was processing",
                all("message" not in (r.get("summary") or {}) for r in failed))

        s.check("a run is append-only",
                refused("UPDATE automation_runs SET outcome = 'ok' "
                        "WHERE outcome = 'error'") is not None)
        s.check("…and the summary of one cannot be rewritten",
                refused("UPDATE automation_runs SET summary = '{\"removed\": 999}'::jsonb "
                        "WHERE step = 'retention'") is not None)

        one_pass = [p for p in service.passes(limit=10) if p["pass_uid"] == pass_uid]
        s.check("a pass reads as one line", len(one_pass) == 1)
        s.check("…counting its errors", int(one_pass[0]["errors"]) == 1)
        s.check("…and what was skipped", int(one_pass[0]["disabled"]) == 1)

        # -------------------------------------------------------------------
        s.section("a summary too large for a screen is reduced, not stored")
        # -------------------------------------------------------------------
        s.check("a scalar survives", service._safe_summary({"n": 4}) == {"n": 4})
        reduced = service._safe_summary({"text": "x" * 5000})
        s.check("a long string is cut", len(reduced["text"]) == 300)
        wide = service._safe_summary({f"k{i}": i for i in range(200)})
        s.check("a very wide summary is bounded", len(wide) == 40, str(len(wide)))
        odd = service._safe_summary({"thing": object()})
        s.check("something that is not data is replaced by its shape",
                "omitted" in str(odd["thing"]) or isinstance(odd["thing"], str),
                str(odd))

        # -------------------------------------------------------------------
        s.section("a step that is off is skipped by the clock, not just marked")
        # -------------------------------------------------------------------
        err = Suite.raises(service.set_enabled, operator, "retention", enabled=False,
                           reason="short")
        s.check("turning a step off needs a reason", isinstance(err, AutomationError))
        err = Suite.raises(service.set_enabled, operator, "no_such_step", enabled=False,
                           reason="A reason long enough to count.")
        s.check("a step that is not on the clock cannot be turned off",
                isinstance(err, AutomationError) and getattr(err, "status", None) == 404)

        # `privacy` is the one read-only step, so disabling it for this test
        # cannot skip anything that would have changed data.
        off = service.set_enabled(operator, "privacy", enabled=False,
                                  reason="Turned off by automation_check, briefly.")
        s.check("the step is recorded as off", off["enabled"] is False)
        s.check("…and the clock reads it", "privacy" in service.disabled_steps())

        summary = maintenance.run_once()
        if summary.get("skipped") == "locked":
            s.check("another pass held the lock, so this one stood aside", True)
        else:
            s.check("the clock skipped the disabled step",
                    summary.get("privacy") == {"skipped": "disabled"},
                    str(summary.get("privacy")))
            s.check("…and ran the others", len(summary) == len(catalog.STEPS))
            recorded = fetch_one(
                "SELECT outcome FROM automation_runs WHERE step = 'privacy' "
                "ORDER BY started_at DESC LIMIT 1")
            s.check("…and recorded the skip as a skip, rather than as a success",
                    recorded and recorded["outcome"] == "disabled", str(recorded))
            latest = fetch_one(
                "SELECT count(DISTINCT step) AS n, count(*) AS rows FROM automation_runs "
                "WHERE pass_uid = (SELECT pass_uid FROM automation_runs "
                "ORDER BY started_at DESC LIMIT 1)")
            s.check("a real pass wrote one row for every step",
                    int(latest["n"]) == len(catalog.STEPS), str(dict(latest)))

        back_on = service.set_enabled(operator, "privacy", enabled=True, reason="")
        s.check("turning it back on needs no reason", back_on["enabled"] is True)
        s.check("…and the clock sees it again", "privacy" not in service.disabled_steps())

        # -------------------------------------------------------------------
        s.section("the overview is honest about what it does not know")
        # -------------------------------------------------------------------
        view = service.overview()
        s.check("every step appears", len(view["steps"]) == len(catalog.STEPS))
        s.check("each step carries what happens if it stops",
                all(step["if_it_stops"] for step in view["steps"]))
        s.check("the lateness window is a setting",
                view["late_after_hours"] == service.late_after_hours())
        s.check("the note says an automation is code, not a rule in a table",
                "declared in" in view["note"] and "arbitrary code execution" in view["note"])

        # How a step is named is asked of `classify` directly rather than of
        # the live table. `automation_runs` is written to by every process
        # running a clock — including the development server beside this test
        # run, which inserted a fresh `ok` row for `exports` between an
        # inserted failure and the read of it, and made an earlier version of
        # this check fail for a reason that was not a bug.
        old = fetch_one("SELECT NOW() - INTERVAL '10 days' AS t")["t"]
        recent = fetch_one("SELECT NOW() AS t")["t"]
        cutoff = fetch_one("SELECT NOW() - INTERVAL '36 hours' AS t")["t"]
        failed_run = {"outcome": "error", "started_at": recent}
        ok_run = {"outcome": "ok", "started_at": recent}
        stale_run = {"outcome": "ok", "started_at": old}

        s.check("a step whose last run failed is failing",
                service.classify(failed_run, enabled=True, cutoff=cutoff) == "failing")
        s.check("…and a failure outranks being turned off, because it tried and could not",
                service.classify(failed_run, enabled=False, cutoff=cutoff) == "failing")
        s.check("a step with no run at all is never, not ok",
                service.classify(None, enabled=True, cutoff=cutoff) == "never")
        s.check("…and being turned off outranks that, because somebody chose it",
                service.classify(None, enabled=False, cutoff=cutoff) == "disabled")
        s.check("a step that has not run inside the window is late",
                service.classify(stale_run, enabled=True, cutoff=cutoff) == "late")
        s.check("…and one that ran inside it is ok",
                service.classify(ok_run, enabled=True, cutoff=cutoff) == "ok")
        s.check("ok is the only state nobody has to act on",
                service.STATES[-1] == "ok" and len(service.STATES) == 5)

        # The integration side, written so another process writing a pass
        # cannot make it fail: whatever the table says now, the view must
        # agree with `classify` about it.
        live = service.overview()
        rows = {r["step"]: dict(r) for r in fetch_all(
            "SELECT DISTINCT ON (step) step, outcome, started_at FROM automation_runs "
            "ORDER BY step, started_at DESC")}
        controls = {r["step"]: bool(r["enabled"]) for r in fetch_all(
            "SELECT step, enabled FROM automation_controls")}
        window = fetch_one("SELECT NOW() - make_interval(hours => %s) AS t",
                           [service.late_after_hours()])["t"]
        disagreed = [
            step["name"] for step in live["steps"]
            if step["state"] != service.classify(
                rows.get(step["name"]), enabled=controls.get(step["name"], True),
                cutoff=window)]
        s.check("the view names every step exactly as classify would",
                disagreed == [], str(disagreed))
        s.check("every state the view reports is one of the five",
                all(step["state"] in service.STATES for step in live["steps"]))
        s.check("…and everything not ok is listed as needing attention",
                {n["name"] for n in live["needs_attention"]}
                == {step["name"] for step in live["steps"] if step["state"] != "ok"})

        service.set_enabled(operator, "privacy", enabled=False,
                            reason="Checking that an off step is not reported as tidy.")
        with_off = service.overview()
        off_step = {step["name"]: step for step in with_off["steps"]}["privacy"]
        s.check("a disabled step reads as disabled, not as ok",
                off_step["state"] == "disabled", off_step["state"])
        s.check("…and it carries the reason it was turned off",
                "not reported as tidy" in (off_step["disabled_reason"] or ""))
        s.check("…and it appears as needing attention rather than as a tidy off",
                any(n["name"] == "privacy" and n["state"] == "disabled"
                    for n in with_off["needs_attention"]),
                str(with_off["needs_attention"]))
        service.set_enabled(operator, "privacy", enabled=True, reason="")

        # -------------------------------------------------------------------
        s.section("an erased account does not take the record with it")
        # -------------------------------------------------------------------
        # The trap found by auditing the earlier stages: `actor_id` carries
        # ON DELETE SET NULL, which is an UPDATE, and a trigger refusing every
        # UPDATE would make the account undeletable.
        victim = fx.user("auto-leaver")
        service.record_pass(str(uuid.uuid4()), [
            {"step": "retention", "outcome": "ok", "summary": {"removed": 0},
             "duration_ms": 1, "trigger": "manual", "actor_id": victim.id}])
        s.check("a manual run names who ran it",
                int(fetch_one("SELECT count(*) AS n FROM automation_runs "
                              "WHERE actor_id = %s", [victim.id])["n"]) == 1)
        s.check("the account that ran it can still be erased",
                refused("DELETE FROM app_users WHERE id = %s", [victim.id]) is None)
        s.check("…and the run is still there, with no actor",
                int(fetch_one("SELECT count(*) AS n FROM automation_runs "
                              "WHERE step = 'retention' AND trigger = 'manual' "
                              "AND actor_id IS NULL")["n"]) >= 1)

    finally:
        try:
            if table_exists("automation_runs"):
                execute("DELETE FROM automation_runs")
                execute("DELETE FROM automation_controls")
        except Exception as exc:  # noqa: BLE001
            print(f"  (cleanup of this suite's rows: {type(exc).__name__})")
        fx.cleanup()
        if applied_here:
            for table in TABLES:
                execute(f"DROP TABLE IF EXISTS {table} CASCADE")
            execute("DROP FUNCTION IF EXISTS fn_automation_runs_immutable() CASCADE")
            execute("DELETE FROM platform_settings WHERE key = 'automation.late_after_hours'")
            print("  (the schema was applied by this suite and has been removed again)")

    s.finish()


if __name__ == "__main__":
    main()
