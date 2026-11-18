"""A promise you cannot check is not recordable, and an empty register says so.

    Backend/.venv/Scripts/python.exe Backend/scratchpad/continuity_check.py

This stage's whole risk is inventing numbers. There is no backup infrastructure
in this repository, no database-backed model configuration, and no usage table —
so the temptation at every turn is a page that shows a figure nobody measured.
What is proved here is that it refuses to:

* **An objective can only name a metric this system measures.** Three of them,
  each with the query behind it, refused in Python *and* by a CHECK — so an
  unmeasurable promise cannot be written even from psql.
* **Below the sample floor the answer is "not enough data", not a figure.** A
  hundred per cent success rate over three jobs is not a measurement, and
  `value` is NULL where zero would have been a lie. The measurement table's own
  CHECK keeps `met` and `value` NULL together.
* **An empty backup register answers "not known".** Not zero, not the target.
  Measured by reading the summary with nothing recorded.
* **Usage is counted exactly as the enforcement counts it**, so the Command
  Center cannot show a figure that disagrees with a refusal a customer just
  received. Measured against `orchestration/quotas.py`'s own definition.
* **The model layer reports itself read-only**, because it is: its
  configuration comes from deployment settings. `platform.ai.change` has no
  route and the response says why rather than offering a control that would not
  work.
* And none of the three surfaces carries a customer's work.

## About the tables

`schema/platform_continuity.sql` is the user's to apply. If it is not applied
this suite applies it, runs, and drops the four tables and their function
again. Nothing in it attaches a trigger to any existing table.

Self-cleaning.
"""
from __future__ import annotations

import json
import os
import re
import secrets
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
os.environ.setdefault("ORCHESTRATION_WORKERS_ENABLED", "false")
os.environ.setdefault("HEALING_WORKER_ENABLED", "false")

from authz_fixture import Fixture, Suite  # noqa: E402

from Backend.authz import registry as R  # noqa: E402
from Backend.db import (as_jsonb, db_cursor, execute, fetch_all, fetch_one, init_pool,  # noqa: E402
                        table_exists, to_jsonable)
from Backend.operations import OperationsError, ai, continuity, metering  # noqa: E402

BACKEND = Path(__file__).resolve().parents[1]
SCHEMA = BACKEND / "schema" / "platform_continuity.sql"
TABLES = ("objective_measurements", "service_objectives", "backup_records", "restore_tests")

SECRET = "SECRETWORKPAYLOAD"


def _code_only(source: str) -> str:
    """The source with its docstrings and comments removed.

    A content check has to look at what the code *does*. Matching the word
    anywhere would fail on the comment that explains why the column is left
    alone, which would make the check an argument against documenting the rule.
    """
    import ast

    lines = source.splitlines()
    blank: set[int] = set()
    try:
        tree = ast.parse(source)
    except SyntaxError:  # pragma: no cover - a file that does not parse fails elsewhere
        tree = None
    if tree is not None:
        for node in ast.walk(tree):
            if not isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef,
                                     ast.ClassDef)):
                continue
            body = getattr(node, "body", None)
            if not body or not isinstance(body[0], ast.Expr):
                continue
            first = body[0].value
            if isinstance(first, ast.Constant) and isinstance(first.value, str):
                blank.update(range(first.lineno - 1, (first.end_lineno or first.lineno)))
    kept = [line for index, line in enumerate(lines)
            if index not in blank and not line.lstrip().startswith("#")]
    return "\n".join(kept)


def staff(fx: Fixture, user, *capabilities: str):
    p = fx.principal(user, user.personal_id)
    object.__setattr__(p, "_grants", frozenset((c, None) for c in capabilities))
    return p


def refused(sql: str, params=None) -> str | None:
    try:
        execute(sql, params or [])
        return None
    except Exception as exc:  # noqa: BLE001
        return str(exc).split("\n")[0]


def ai_jobs(org_id: int, user_id: int, *, count: int, succeeded: int,
            minutes_ago: int = 120) -> list[int]:
    """Real AI jobs, so the measurements measure something.

    The whole request -> workflow -> job chain, because `orch_jobs.workflow_id`
    is NOT NULL and a job without one is not a shape this system produces.

    `minutes_ago` matters more than it looks: the plan's AI-run limit counts since
    **midnight UTC**, so a suite that only ever made jobs two hours old would
    compare zero against zero in the small hours of UTC and pass without
    proving anything. Some of them are made now, on purpose.
    """
    made: list[int] = []
    for index in range(count):
        request = execute(
            "INSERT INTO orch_requests (organization_id, user_id, operation, execution_mode, "
            "request_fingerprint) VALUES (%s, %s, 'rag.answer', 'detached', %s) RETURNING id",
            [org_id, user_id, secrets.token_hex(8)], returning=True)[0]
        workflow = execute(
            "INSERT INTO orch_workflows (request_id, organization_id, user_id, operation, status) "
            "VALUES (%s, %s, %s, 'rag.answer', 'succeeded') RETURNING id",
            [request["id"], org_id, user_id], returning=True)[0]
        row = execute(
            """
            INSERT INTO orch_jobs (job_uid, workflow_id, request_id, organization_id, user_id,
                                   operation, queue_class, execution_mode, priority_class,
                                   slo_class, gate_priority, status, attempts, max_attempts,
                                   payload, tenant, model_name, tokens_input, tokens_output,
                                   llm_latency_ms, created_at, queued_at, started_at, finished_at)
            VALUES (gen_random_uuid(), %s, %s, %s, %s, 'rag.answer', 'ai', 'detached',
                    'interactive', 'heavy', 50, %s, 1, 3, %s, %s, 'qwen3:8b', 100, 200, 1500,
                    NOW() - make_interval(mins => %s), NOW() - make_interval(mins => %s),
                    NOW() - make_interval(mins => %s), NOW() - make_interval(mins => %s))
            RETURNING id
            """,
            [workflow["id"], request["id"], org_id, user_id,
             "succeeded" if index < succeeded else "failed",
             as_jsonb({"question": SECRET}), as_jsonb({"case_uid": SECRET}),
             minutes_ago, minutes_ago, minutes_ago - 1, minutes_ago - 2],
            returning=True)[0]
        made.append(int(row["id"]))
    return made


def main() -> None:  # noqa: C901 - one suite, read top to bottom
    s = Suite("continuity")
    fx = Fixture()
    init_pool()
    applied_here = False
    made: list[int] = []

    try:
        # -------------------------------------------------------------------
        s.section("static: nothing here invents a number")
        # -------------------------------------------------------------------
        sources = {name: (BACKEND / "operations" / f"{name}.py").read_text(encoding="utf-8")
                   for name in ("metering", "ai", "continuity")}
        joined = "\n".join(sources.values())
        TENANT = re.compile(r"\bworkspace_(documents|document_chunks|artifacts|sessions|messages|"
                            r"matters|events|practice_items)\b")
        s.check("none of the three reads a workspace table or imports a matter module",
                not TENANT.search(joined) and "Backend.casespace" not in joined)
        # Compared against the code with its docstrings and comments stripped.
        # `operations/ai.py` names `source_documents` in prose, to say it is
        # deliberately not read — and a check that failed on an explanation
        # would teach everyone to stop writing them.
        FORBIDDEN = ("j.payload", "j.result", "j.error_detail", ".case_uid", "source_documents",
                     "source_chunks", "source_paragraphs")
        # Stripped per module, then joined: concatenating first makes every
        # module docstring but the first a plain expression, which `ast`
        # correctly does not treat as a docstring — and the check then
        # fails on the sentence explaining the rule.
        code = "\n".join(_code_only(src) for src in sources.values())
        named = [c for c in FORBIDDEN if c in code]
        s.check("and none of them selects a job's or a result's own content",
                not named, str(named))
        s.check("…and ai.py does say in prose that it leaves those alone",
                "source_documents" in sources["ai"])
        s.check("the measurable metrics are the three the database also allows",
                set(continuity.METRICS) == {"job_success_rate", "job_latency_p95_seconds",
                                            "queue_wait_p95_seconds"})
        schema_text = SCHEMA.read_text(encoding="utf-8")
        for metric in continuity.METRICS:
            s.check(f"{metric} is in the schema's own CHECK, so psql cannot write past it",
                    f"'{metric}'" in schema_text)
        s.check("every metric says what measures it, so a reader can go and look",
                all(m.get("measures") and m.get("unit") for m in continuity.METRICS.values()))
        s.check("recording a continuity fact is its own capability, apart from reading one",
                "platform.continuity.record" in R.PLATFORM_CAPABILITIES
                and "platform.continuity.record" in R.PLATFORM_GRANTED_CAPABILITIES)
        s.check("attesting that a restore worked needs step-up and a second person, because a "
                "recovery claim is what a plan rests on",
                "platform.backups.verify" in R.PLATFORM_STEP_UP
                and "platform.backups.verify" in R.PLATFORM_NEEDS_APPROVAL)
        s.check("…and recording a backup does not, because that is bookkeeping",
                "platform.continuity.record" not in R.PLATFORM_STEP_UP
                and "platform.continuity.record" not in R.PLATFORM_NEEDS_APPROVAL)
        s.check("changing the model layer has no route, and the catalogue says why",
                "platform.ai.change" in R.PLATFORM_CAPABILITIES
                and 'require_capability("platform.ai.change")'
                not in (BACKEND / "operations" / "router.py").read_text(encoding="utf-8"))

        s.section("usage is counted the way the enforcement counts it")
        enforcing = (BACKEND / "orchestration" / "quotas.py").read_text(encoding="utf-8")
        s.check("the AI-run count is the enforcing query: AI queue, since midnight UTC",
                "queue_class = 'ai'" in enforcing and "created_at >= %s" in enforcing
                and "queue_class = 'ai'" in sources["metering"]
                and "created_at >= %s" in sources["metering"])
        s.check("…and the definition is written down beside it rather than left to be compared",
                "midnight UTC" in metering.DEFINITIONS["ai_runs_per_day"])
        exporting = (BACKEND / "exports" / "service.py").read_text(encoding="utf-8")
        s.check("the export count is the enforcing query: 30 days, not counting failed ones",
                "INTERVAL '30 days'" in exporting and "status <> 'failed'" in exporting
                and "INTERVAL '30 days'" in sources["metering"]
                and "status <> 'failed'" in sources["metering"])
        s.check("the one limit that is stored and not enforced says so",
                any("nothing refuses an upload" in str(v) for v in [sources["metering"]]))

        # -------------------------------------------------------------------
        s.section("setup: a tenant with real AI jobs")
        # -------------------------------------------------------------------
        boss = fx.user("Boss")
        engineer = fx.user("Engineer")
        fx.platform_staff(engineer, "admin")
        firm = fx.firm("Continuity Firm", owner=boss)
        fx.entitle(firm, "firm_monthly")
        made = ai_jobs(firm.id, boss.id, count=25, succeeded=24, minutes_ago=120)
        # Three made minutes ago, so the midnight-UTC comparison below is never
        # zero against zero whatever hour this suite happens to run at.
        made += ai_jobs(firm.id, boss.id, count=3, succeeded=3, minutes_ago=10)
        recorder = staff(fx, engineer, "platform.continuity.record")
        verifier = staff(fx, engineer, "platform.backups.verify")
        meter_reader = staff(fx, engineer, "platform.usage.read")

        if not table_exists("service_objectives"):
            err = Suite.raises(continuity.set_objective, recorder, name="Jobs mostly succeed",
                               metric="job_success_rate", target=99, comparison="at_least")
            s.check("without the schema, recording an objective answers 501 and names the file",
                    isinstance(err, OperationsError) and err.status == 501
                    and "platform_continuity.sql" in str(err), str(err))
            empty = continuity.summary()
            s.check("…and the summary says nothing has been recorded and nothing can be",
                    empty["configured"] is False
                    and empty["backups"]["hours_since_last_successful"] is None)
            execute(schema_text)
            applied_here = True
            execute(schema_text)
            s.check("the schema applies, twice", table_exists("service_objectives")
                    and table_exists("backup_records"))
        else:
            s.check("the schema is already applied, so the real tables are used", True)

        # -------------------------------------------------------------------
        s.section("an empty backup register answers 'not known', never zero")
        # -------------------------------------------------------------------
        blank = continuity.summary()
        s.check("it is configured now", blank["configured"] is True)
        s.check("no backup has been recorded", blank["backups"]["recorded"] is False)
        s.check("how long since the last copy is null, not zero",
                blank["backups"]["hours_since_last_successful"] is None)
        s.check("…and it says why in words a reader can act on",
                "no backup has been recorded" in blank["backups"]["why_not_known"])
        s.check("no restore has been tested, and that is said rather than scored",
                blank["restores"]["recorded"] is False
                and "hypothesis" in blank["restores"]["note"])
        s.check("the summary says plainly that nothing here takes a backup",
                "takes a backup" in blank["infrastructure_note"])
        body = json.dumps(to_jsonable(blank), default=str)
        s.check("and there is no invented recovery figure anywhere in it",
                "rpo" not in body.lower() and "rto" not in body.lower(), body[:200])

        # -------------------------------------------------------------------
        s.section("a promise you cannot check cannot be recorded")
        # -------------------------------------------------------------------
        err = Suite.raises(continuity.set_objective, recorder,
                           name="Customers are always happy", metric="customer_happiness",
                           target=99, comparison="at_least")
        s.check("an unmeasurable metric is refused",
                isinstance(err, OperationsError), f"{type(err).__name__}: {err}")
        s.check("…and the refusal names what it does measure",
                "job_success_rate" in str(err), str(err))
        s.check("…and the database refuses it too, so psql cannot write past the service",
                refused("INSERT INTO service_objectives (name, metric, target, comparison) "
                        "VALUES ('A promise nobody can check', 'customer_happiness', 99, "
                        "'at_least')") is not None)
        s.check("a window longer than 90 days is refused — that is a historical note, not an objective",
                refused("INSERT INTO service_objectives (name, metric, target, comparison, "
                        "window_days) VALUES ('A year of data', 'job_success_rate', 99, "
                        "'at_least', 400)") is not None)
        s.check("two objectives over the same metric and scope are refused, so a screen cannot "
                "read whichever it happened to find",
                refused("INSERT INTO service_objectives (name, metric, target, comparison) "
                        "VALUES ('First promise here', 'queue_wait_p95_seconds', 5, 'at_most')")
                is None
                and refused("INSERT INTO service_objectives (name, metric, target, comparison) "
                            "VALUES ('Second promise here', 'queue_wait_p95_seconds', 9, "
                            "'at_most')") is not None)
        execute("DELETE FROM service_objectives WHERE name = 'First promise here'")

        s.section("…and one you can is measured against real jobs")
        good = continuity.set_objective(recorder, name="AI answers mostly succeed",
                                        metric="job_success_rate", target=90,
                                        comparison="at_least", operation="rag.answer",
                                        minimum_samples=20)
        s.check("it is recorded and measured at once", good["value"] is not None, str(good))
        expected = fetch_one(
            """
            SELECT round(100.0 * count(*) FILTER (WHERE status = 'succeeded') / count(*), 3) AS rate
              FROM orch_jobs
             WHERE operation = 'rag.answer' AND organization_id = %s
               AND finished_at > NOW() - INTERVAL '30 days'
               AND status NOT IN ('created', 'queued', 'running', 'retrying', 'committing',
                                  'cancelled')
            """,
            [firm.id])["rate"]
        s.check("…and the figure is the one the jobs actually support",
                abs(float(good["value"]) - float(expected)) < 0.01,
                f"{good['value']} vs {expected}")
        s.check("…and it is met", good["met"] is True)
        strict = continuity.set_objective(recorder, name="AI answers nearly always succeed",
                                          metric="job_latency_p95_seconds", target=1,
                                          comparison="at_most", operation="rag.answer",
                                          minimum_samples=20)
        s.check("a latency objective the service misses reads as not met",
                strict["met"] is False, str(strict))
        thin = continuity.set_objective(recorder, name="Queue waits stay short",
                                        metric="queue_wait_p95_seconds", target=5,
                                        comparison="at_most", operation="rag.answer",
                                        minimum_samples=10_000)
        s.check("above the sample floor there is not enough data, and the value is null",
                thin["value"] is None and thin["met"] is None, str(thin))
        s.check("…and it says how many it had and how many it needed",
                "10000 needed" in (thin["not_measurable_because"] or "").replace(";", "")
                or "10000" in (thin["not_measurable_because"] or ""),
                thin["not_measurable_because"])

        listed = continuity.objectives()
        s.check("every objective reports its unit and what measures it",
                all(r["unit"] and r["measures"] for r in listed["results"]))
        s.check("…and whether it is met, or that there is not enough to say",
                sorted({str(r["met"]) for r in listed["results"]}) == ["False", "None", "True"],
                str([r["met"] for r in listed["results"]]))

        s.section("the measurements are kept, so a trend exists")
        with db_cursor(commit=True) as cur:
            counts = continuity.measure_all(cur)
        s.check("the pass measures every objective", int(counts["measurements"]) == 3, str(counts))
        s.check("…and says how many it could not measure", int(counts["not_measurable"]) == 1)
        rows = fetch_all("SELECT value, met, sample_size FROM objective_measurements "
                         "ORDER BY id")
        s.check("a measurement with no value records no verdict either",
                [r["met"] for r in rows if r["value"] is None] == [None])
        s.check("a measurement cannot be rewritten",
                refused("UPDATE objective_measurements SET value = 100") is not None)
        s.check("nor can one be removed while its objective exists",
                refused("DELETE FROM objective_measurements") is not None)
        s.check("but an objective can be deleted and takes its measurements with it, so an "
                "append-only child does not block the parent",
                refused("DELETE FROM service_objectives WHERE name = 'Queue waits stay short'")
                is None)
        s.check("…leaving no orphan",
                int(fetch_one("SELECT count(*) AS n FROM objective_measurements m "
                              "LEFT JOIN service_objectives o ON o.id = m.objective_id "
                              "WHERE o.id IS NULL")["n"]) == 0)

        # -------------------------------------------------------------------
        s.section("the backup register, and what it refuses to claim")
        # -------------------------------------------------------------------
        err = Suite.raises(continuity.record_backup, recorder, target="database",
                           status="succeeded", started_at="2026-11-17T02:00:00Z")
        s.check("a backup that succeeded but never finished is refused",
                isinstance(err, OperationsError) and "finished" in str(err), str(err))
        s.check("…and the database refuses it too",
                refused("INSERT INTO backup_records (target, status, started_at) "
                        "VALUES ('database', 'succeeded', NOW())") is not None)
        s.check("a copy that finished before it started is refused",
                refused("INSERT INTO backup_records (target, status, started_at, finished_at) "
                        "VALUES ('database', 'partial', NOW(), NOW() - INTERVAL '1 hour')")
                is not None)
        recorded = continuity.record_backup(
            recorder, target="database", status="succeeded",
            started_at="2026-11-17T02:00:00Z", finished_at="2026-11-17T02:14:00Z",
            size_bytes=1024, location_note="Offsite, ask operations for the path.",
            source="manual")
        s.check("a complete record is accepted", bool(recorded["uid"]))
        s.check("…and says a person entered it, not infrastructure",
                recorded["source"] == "manual")
        filled = continuity.summary()
        s.check("now there is a recorded copy", filled["backups"]["recorded"] is True)
        s.check("…and how long since it is derived from the register and nothing else",
                isinstance(filled["backups"]["hours_since_last_successful"], float))
        s.check("…and each target says how many of its records came from infrastructure",
                all("reported_by_infrastructure" in t for t in filled["backups"]["targets"]))

        s.section("a restore test is the claim a recovery plan rests on")
        err = Suite.raises(continuity.record_restore, recorder,
                           performed_at="2026-11-17T03:00:00Z", outcome="succeeded")
        s.check("recording one without the verify capability is refused",
                err is not None, f"{type(err).__name__}: {err}")
        err = Suite.raises(continuity.record_restore, verifier,
                           performed_at="2026-11-17T03:00:00Z", outcome="failed")
        s.check("a failed restore test with no findings is refused — that is the most useful "
                "record here and the least useful empty",
                isinstance(err, OperationsError) and "what went wrong" in str(err), str(err))
        s.check("the database refuses it too",
                refused("INSERT INTO restore_tests (performed_at, outcome) "
                        "VALUES (NOW(), 'failed')") is not None)
        s.check("and it needs a second person, so it is refused while approvals are not configured",
                Suite.raises(continuity.record_restore, verifier,
                             performed_at="2026-11-17T03:00:00Z", outcome="succeeded",
                             duration_minutes=38, notes="Restored to a scratch database.",
                             password="whatever") is not None)
        s.check("so no restore has been tested, and the summary still says so",
                continuity.summary()["restores"]["recorded"] is False)

        # -------------------------------------------------------------------
        s.section("usage reads true, and matches the enforcement")
        # -------------------------------------------------------------------
        totals = metering.totals(days=7)
        s.check("the jobs are counted", int(totals["totals"]["jobs"]) >= 25,
                str(totals["totals"]["jobs"]))
        s.check("…by operation", any(r["operation"] == "rag.answer" for r in totals["by_operation"]))
        s.check("…and by model", any(r["model"] == "qwen3:8b" for r in totals["by_model"]))
        s.check("a cost of zero is said to be a real answer, not a missing one",
                "zero is a real answer" in totals["cost_note"])
        per_org = metering.organization(firm.uid, days=7)
        s.check("one workspace's usage is its own",
                any(r["operation"] == "rag.answer" and int(r["jobs"]) >= 25
                    for r in per_org["by_operation"]))
        limits = {r["limit"]: r for r in per_org["limits"]}
        s.check("the AI run limit is counted, with its definition beside it",
                limits["ai_runs_per_day"]["used"] is not None
                and "midnight UTC" in limits["ai_runs_per_day"]["definition"])
        # The enforcing query, verbatim, with the boundary computed in Python
        # exactly as both sides compute it. An earlier version of this check
        # used `date_trunc('day', NOW() AT TIME ZONE 'UTC')`, which is a naive
        # timestamp and gets coerced back through the session timezone — a
        # different midnight, and a disagreement that was the check's fault and
        # not the service's. Which is the trap this comparison exists to catch.
        from datetime import datetime, timezone

        midnight = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
        enforced = int(fetch_one(
            "SELECT count(*) AS n FROM orch_jobs WHERE organization_id = %s "
            "AND queue_class = 'ai' AND created_at >= %s", [firm.id, midnight])["n"])
        s.check("there is something to compare — jobs exist inside today's UTC window",
                enforced >= 3, str(enforced))
        s.check("…and it agrees with what the enforcement would count",
                int(limits["ai_runs_per_day"]["used"]) == enforced,
                f"metering {limits['ai_runs_per_day']['used']} vs enforcement {enforced}")
        s.check("…and the window resets at the next midnight UTC, which is said rather than implied",
                limits["ai_runs_per_day"]["resets_at"] is not None
                and limits["ai_runs_per_day"]["resets_at"] > midnight)
        s.check("the limit that is stored and not enforced says so rather than showing a bar",
                "nothing refuses an upload" in limits["storage_gb"]["definition"])
        blob = json.dumps(to_jsonable([totals, per_org, metering.by_organization(days=7),
                                       metering.capacity()]), default=str)
        s.check("no usage surface carries the customer's work", SECRET not in blob)

        # -------------------------------------------------------------------
        s.section("the model layer tells the truth about itself")
        # -------------------------------------------------------------------
        config = ai.configuration()
        s.check("it reports itself not editable", config["editable"] is False)
        s.check("…and says why, so a reader is not left looking for the control",
                "deployment settings" in config["editable_note"])
        s.check("the models it names are the ones the model layer itself reads",
                [m["model"] for m in config["local_models"]]
                == __import__("Backend.orchestration.control_plane",
                              fromlist=["x"]).local_models())
        s.check("the external rung reports through the governance layer's own status",
                "platform_enabled" in config["external"] and "reasons" in config["external"])
        rules = ai.routing()
        s.check("privileged work product is never external, and that is stated as a rule not a "
                "setting", "privileged" in rules["never_external"] and "not a setting" in rules["note"])
        behaviour = ai.behaviour(days=7)
        s.check("what the models produced is measured", any(
            r["model"] == "qwen3:8b" and int(r["jobs"]) >= 25 for r in behaviour["by_model"]))
        s.check("…with validation and degradation as classes, not as content",
                isinstance(behaviour["validation"], list)
                and isinstance(behaviour["degradation"], list))
        s.check("external transfers are counted from the audit stream",
                behaviour["external_transfers"]["recorded"] is True)
        s.check("…and the count is said to be visible to the customer too",
                "own audit log" in behaviour["external_transfers"]["note"])
        blob = json.dumps(to_jsonable([config, rules, behaviour]), default=str)
        s.check("no model surface carries the customer's work", SECRET not in blob)
    finally:
        try:
            if made:
                execute("DELETE FROM orch_job_events WHERE job_id = ANY(%s)", [made])
                execute("DELETE FROM orch_outbox WHERE job_id = ANY(%s)", [made])
                execute("DELETE FROM orch_jobs WHERE id = ANY(%s)", [made])
            if table_exists("service_objectives"):
                execute("DELETE FROM service_objectives WHERE created_by = ANY(%s)",
                        [[u.id for u in fx.users]])
            if table_exists("backup_records"):
                execute("DELETE FROM backup_records WHERE recorded_by = ANY(%s)",
                        [[u.id for u in fx.users]])
        except Exception as exc:  # noqa: BLE001
            print(f"  (cleanup note: {type(exc).__name__}: {exc})")
        if applied_here:
            for table in TABLES:
                execute(f"DROP TABLE IF EXISTS {table} CASCADE")
            execute("DROP FUNCTION IF EXISTS fn_objective_measurements_immutable() CASCADE")
            print("  (the schema was applied by this suite and has been removed again)")

    s.finish(fx)


if __name__ == "__main__":
    main()
