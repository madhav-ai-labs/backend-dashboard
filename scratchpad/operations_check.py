"""An operational view shows shapes, not work.

    Backend/.venv/Scripts/python.exe Backend/scratchpad/operations_check.py

The temptation in operations tooling is the whole reason the Command Center has
a content rule: a staff engineer debugging a failure wants the payload, and the
payload is somebody's case. So the thing proved hardest here is what a
platform-wide job view does **not** carry:

* not `payload` or `result` — the work itself;
* not `error_detail` — an exception's own words, which routinely quote the input;
* not `case_uid` or `matter_id` — which matter it was about;
* not `tenant`, `version_snapshot` or `dedupe_key` — all derived from the input;
* not even `user_id` — across tenants, who in a firm was working on what and
  when is a profile of a customer's staff, and nothing operational needs it.

Measured against a real failed job belonging to a real fixture tenant, with the
customer's own words planted in every one of those columns and then looked for
in everything the staff surfaces return.

Also proved:

* a dead-lettered job is retried through the one implementation, for its own
  tenant, and a job interrupted mid-commit is refused without `force`;
* an incident is cheap to raise and expensive to resolve, and every change
  lands in a timeline that cannot be rewritten;
* a case links to the support grant that was needed rather than being a way
  into the workspace;
* an append-only child does not make its parent undeletable — the fault shipped
  twice before it was caught.

## About the tables

`schema/platform_operations.sql` is the user's to apply. If it is already
applied this suite uses the real tables; if not, it applies the file, runs, and
drops the four tables and their functions again. The file creates four new
tables and attaches triggers to nothing else.

Self-cleaning.
"""
from __future__ import annotations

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
from Backend.db import as_jsonb, execute, fetch_all, fetch_one, init_pool, table_exists  # noqa: E402
from Backend.operations import OperationsError, cases, incidents, jobs, overview  # noqa: E402

BACKEND = Path(__file__).resolve().parents[1]
SCHEMA = BACKEND / "schema" / "platform_operations.sql"
TABLES = ("incident_events", "incidents", "support_case_notes", "support_cases")

#: Planted in every column of `orch_jobs` that could carry somebody's work. If
#: any of these strings reaches a staff surface, the content rule is broken.
SECRETS = {
    "payload": "SECRETPAYLOAD",
    "result": "SECRETRESULT",
    "error_detail": "SECRETERROR",
    "case_uid": "SECRETCASE",
    "dedupe_key": "SECRETDEDUPE",
}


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


def dead_job(org_id: int, user_id: int, *, error_code: str = "model_unavailable") -> str:
    """A dead-lettered job with the customer's work in every field that can hold it.

    The whole chain — request, workflow, job — because `orch_jobs.workflow_id`
    is NOT NULL and a job without one is not a shape this system ever produces.
    Testing against a row the schema would refuse would prove nothing.
    """
    request = execute(
        "INSERT INTO orch_requests (organization_id, user_id, operation, execution_mode, "
        "request_fingerprint) VALUES (%s, %s, 'drafting.generate', 'detached', %s) RETURNING id",
        [org_id, user_id, secrets.token_hex(8)], returning=True)[0]
    workflow = execute(
        "INSERT INTO orch_workflows (request_id, organization_id, user_id, operation, status) "
        "VALUES (%s, %s, %s, 'drafting.generate', 'failed') RETURNING id",
        [request["id"], org_id, user_id], returning=True)[0]
    row = execute(
        """
        INSERT INTO orch_jobs (job_uid, workflow_id, request_id, organization_id, user_id,
                               operation, queue_class, execution_mode, priority_class, slo_class,
                               gate_priority, status, attempts, max_attempts, payload, result,
                               error_code, error_detail, case_uid, dedupe_key, tenant,
                               model_name, created_at, finished_at)
        VALUES (gen_random_uuid(), %s, %s, %s, %s, 'drafting.generate', 'ai', 'detached',
                'interactive', 'heavy', 50, 'dead_letter', 3, 3, %s, %s, %s, %s, %s, %s, %s,
                'qwen3:8b', NOW(), NOW())
        RETURNING job_uid::text AS uid, id
        """,
        [workflow["id"], request["id"], org_id, user_id,
         as_jsonb({"prompt": SECRETS["payload"]}), as_jsonb({"draft": SECRETS["result"]}),
         error_code, SECRETS["error_detail"], SECRETS["case_uid"], SECRETS["dedupe_key"],
         as_jsonb({"case_uid": SECRETS["case_uid"]})],
        returning=True)[0]
    # `data` is jsonb and holds whatever the event carried, which is why the
    # staff view selects the event name and the time and nothing else.
    execute("INSERT INTO orch_job_events (job_id, workflow_id, seq, event, data) "
            "VALUES (%s, %s, 1, 'failed', %s)",
            [row["id"], workflow["id"], as_jsonb({"error_detail": SECRETS["error_detail"]})])
    return row["uid"]


def leaked(blob: str) -> list[str]:
    return [name for name, value in SECRETS.items() if value in blob]


def main() -> None:  # noqa: C901 - one suite, read top to bottom
    s = Suite("operations")
    fx = Fixture()
    init_pool()
    applied_here = False
    made_jobs: list[str] = []

    try:
        # -------------------------------------------------------------------
        s.section("static: the column list is the whole rule")
        # -------------------------------------------------------------------
        sources = {name: (BACKEND / "operations" / f"{name}.py").read_text(encoding="utf-8")
                   for name in ("jobs", "incidents", "cases", "overview", "router")}
        joined = "\n".join(sources.values())
        FORBIDDEN = ("j.payload", "j.result", "j.error_detail", "j.case_uid", "j.matter_id",
                     "j.tenant", "j.version_snapshot", "j.dedupe_key", "j.user_id")
        named = [c for c in FORBIDDEN if c in joined]
        s.check("no module behind the staff API selects a job's work",
                not named, str(named))
        s.check("the job view has one column list, so there is one place to get it wrong",
                jobs.SAFE_COLUMNS.count("AS uid") == 1 and "payload" not in jobs.SAFE_COLUMNS)
        s.check("and it reads orch_job_events for the event, never the detail",
                "SELECT event, created_at FROM orch_job_events" in sources["jobs"])
        TENANT = re.compile(r"\bworkspace_(documents|document_chunks|artifacts|sessions|messages|"
                            r"matters|events|practice_items)\b")
        s.check("operations reads no workspace table and imports no matter module",
                not TENANT.search(joined) and "Backend.casespace" not in joined)
        actors = []
        for name in ("incidents", "cases", "jobs"):
            # Public actions only. `_require_tables(actor, capability)` takes an
            # actor so it can gate on permission *before* it says anything
            # about the deployment, and is not itself an action.
            for match in re.finditer(r"^def (?!_)([a-z_]+)\(actor", sources[name], re.MULTILINE):
                body = sources[name][match.start():]
                cut = body.find("\ndef ", 1)
                if "sensitive.perform(" not in body[:cut if cut > 0 else len(body)]:
                    actors.append(f"{name}.{match.group(1)}")
        s.check("every action that takes an actor goes through sensitive.perform",
                not actors, str(actors))
        # A 501 naming an unapplied schema file is information about this
        # deployment. Somebody with no permission to act should be refused
        # before they are told it — the order `sensitive.perform` uses
        # internally, and which a precondition in front of it would invert.
        ungated = [name for name in ("incidents", "cases")
                   if "sensitive.gate(actor, capability)" not in sources[name]]
        s.check("and a precondition in front of it refuses on permission first",
                not ungated, str(ungated))
        s.check("…with the capability its own action is about, not a guess",
                sources["incidents"].count('_require_tables(actor, "platform.incidents.manage")')
                >= 3)
        s.check("raising an incident needs neither a credential nor a second person, because "
                "during an outage the cost of not raising one is the whole review",
                "platform.incidents.manage" not in R.PLATFORM_STEP_UP
                and "platform.incidents.manage" not in R.PLATFORM_NEEDS_APPROVAL)
        s.check("retrying a job is its own capability, apart from reading them",
                "platform.jobs.retry" in R.PLATFORM_CAPABILITIES
                and "platform.jobs.read" in R.PLATFORM_CAPABILITIES
                and "platform.jobs.retry" in R.PLATFORM_ADMIN_CAPABILITIES)
        s.check("…and both need an explicit grant",
                {"platform.jobs.read", "platform.jobs.retry", "platform.incidents.read",
                 "platform.incidents.manage", "platform.cases.read", "platform.cases.manage"}
                <= set(R.PLATFORM_GRANTED_CAPABILITIES))
        s.check("the existing per-tenant routes are not duplicated — this adds the view across "
                "tenants and nothing else",
                "/platform/operations/jobs" in sources["router"]
                and "orchestration/router.py" in sources["router"])

        # -------------------------------------------------------------------
        s.section("setup: a real tenant with a real failed job")
        # -------------------------------------------------------------------
        boss = fx.user("Boss")
        engineer = fx.user("Engineer")
        fx.platform_staff(engineer, "admin")
        firm = fx.firm("Operations Firm", owner=boss)
        made_jobs.append(dead_job(firm.id, boss.id))
        reader = staff(fx, engineer, "platform.jobs.read")
        retrier = staff(fx, engineer, "platform.jobs.retry")

        if not table_exists("incidents"):
            err = Suite.raises(incidents.open, staff(fx, engineer, "platform.incidents.manage"),
                               title="The model service stopped answering")
            s.check("without the schema, raising an incident answers 501 and names the file",
                    isinstance(err, OperationsError) and err.status == 501
                    and "platform_operations.sql" in str(err), str(err))
            s.check("…and the job view works anyway, because it reads tables that already exist",
                    len(jobs.dead_letters()) >= 1)
            execute(SCHEMA.read_text(encoding="utf-8"))
            applied_here = True
            execute(SCHEMA.read_text(encoding="utf-8"))
            s.check("the schema applies, twice", table_exists("incidents")
                    and table_exists("support_cases"))
        else:
            s.check("the schema is already applied, so the real tables are used", True)

        # -------------------------------------------------------------------
        s.section("the customer's work does not reach a staff surface")
        # -------------------------------------------------------------------
        import json

        from Backend.db import to_jsonable

        surfaces = {
            "jobs.listing": jobs.listing(status="dead_letter"),
            "jobs.detail": jobs.detail(made_jobs[0]),
            "jobs.dead_letters": jobs.dead_letters(),
            "jobs.failing": jobs.failing(window_minutes=120),
            "jobs.queues": jobs.queues(),
            "overview.now": overview.now(),
        }
        for name, payload in surfaces.items():
            blob = json.dumps(to_jsonable(payload), default=str)
            found = leaked(blob)
            s.check(f"{name} carries none of the customer's work", not found, str(found))
        one = jobs.detail(made_jobs[0])
        s.check("a job still says which tenant it belongs to, which is the operational fact",
                one["organization"] == firm.name)
        s.check("…and which operation, status and error class it had",
                one["operation"] == "drafting.generate" and one["status"] == "dead_letter"
                and one["error_code"] == "model_unavailable")
        person_keys = [k for k in one if "user" in k or k in ("email", "actor", "person")]
        s.check("…and names no person, because across tenants that is a profile of a firm's staff",
                not person_keys, str(person_keys))
        s.check("its events say what happened, not what it was about",
                [e["event"] for e in one["events"]] == ["failed"]
                and all("detail" not in e for e in one["events"]))

        s.section("…and the tenant's own route still shows the tenant everything")
        own = fetch_one("SELECT error_detail, case_uid FROM orch_jobs WHERE job_uid::text = %s",
                        [made_jobs[0]])
        s.check("the detail is still in the table, for the customer's own route to show them",
                own["error_detail"] == SECRETS["error_detail"],
                "the platform view hides it; it is not deleted")

        # -------------------------------------------------------------------
        s.section("retrying, through the one implementation")
        # -------------------------------------------------------------------
        done = jobs.retry(retrier, made_jobs[0],
                          reason="The model came back; this is safe to run again.")
        s.check("a dead-lettered job goes back on the queue", done.get("status") == "queued"
                or fetch_one("SELECT status FROM orch_jobs WHERE job_uid::text = %s",
                             [made_jobs[0]])["status"] == "queued", str(done))
        s.check("…and the attempt counter is reset by the shared replay, not by this module",
                int(fetch_one("SELECT attempts FROM orch_jobs WHERE job_uid::text = %s",
                              [made_jobs[0]])["attempts"]) == 0)
        s.check("…for its own tenant, not for the staff member's workspace",
                int(fetch_one("SELECT organization_id FROM orch_jobs WHERE job_uid::text = %s",
                              [made_jobs[0]])["organization_id"]) == firm.id)
        err = Suite.raises(jobs.retry, retrier, made_jobs[0],
                           reason="Trying to retry a job that is no longer dead-lettered.")
        s.check("a job that is not dead-lettered cannot be retried",
                isinstance(err, OperationsError) and err.status == 409, str(err))
        interrupted = dead_job(firm.id, boss.id, error_code="commit_interrupted")
        made_jobs.append(interrupted)
        err = Suite.raises(jobs.retry, retrier, interrupted,
                           reason="A job interrupted while saving, retried without force.")
        s.check("a job interrupted while saving is refused without force, because it may already "
                "have written",
                err is not None, f"{type(err).__name__}: {err}")
        s.check("…and that guard is the orchestration layer's, not a copy of it",
                "may already have written" in str(err)
                or "replay with force" in str(err), str(err))

        # -------------------------------------------------------------------
        s.section("an incident is cheap to raise and expensive to resolve")
        # -------------------------------------------------------------------
        manager = staff(fx, engineer, "platform.incidents.manage")
        incident_reader = staff(fx, engineer, "platform.incidents.read")
        raised = incidents.open(manager, title="The model service stopped answering",
                                severity="sev2", affected=["ollama", "drafting.generate"],
                                customer_impact=True)
        s.check("it can be raised with a title alone", bool(raised["uid"]))
        s.check("…and gets a readable reference derived from the id and the year",
                re.fullmatch(r"INC-\d{4}-\d{4}", raised["reference"]) is not None,
                raised["reference"])
        s.check("there is no stored reference column to drift",
                not fetch_all("SELECT column_name FROM information_schema.columns "
                              "WHERE table_schema = 'public' AND table_name = 'incidents' "
                              "AND column_name = 'reference'"))
        s.check("a short title is refused",
                isinstance(Suite.raises(incidents.open, manager, title="down"), OperationsError))
        s.check("a sev2 tells the staff at once",
                bool(fetch_one("SELECT 1 AS found FROM notifications WHERE entity_uid = %s "
                               "AND entity_type = 'incident'", [raised["uid"]])))
        incidents.update(manager, raised["uid"], status="identified",
                         summary="A model process had run out of memory.")
        incidents.note(manager, raised["uid"], text="Restarted the model service at 14:12.")
        incidents.update(manager, raised["uid"], severity="sev1")
        detail = incidents.detail(raised["uid"])
        s.check("every change lands in the timeline, in order",
                [e["event"] for e in detail["timeline"]]
                == ["opened", "status_changed", "summary_updated", "note", "severity_changed"],
                str([e["event"] for e in detail["timeline"]]))
        s.check("the severity scale says what it means, in one place",
                detail["severity_meaning"] == incidents.SEVERITY_MEANING["sev1"])
        s.check("how long it has been going is computed, not stored",
                isinstance(detail["minutes_open"], int))
        err = Suite.raises(incidents.update, manager, raised["uid"], status="resolved")
        s.check("resolving is not something an update can do, because it needs a summary",
                isinstance(err, OperationsError) and "its own action" in str(err), str(err))
        err = Suite.raises(incidents.resolve, manager, raised["uid"], summary="fixed")
        s.check("…and a one-word summary is refused",
                isinstance(err, OperationsError), str(err))
        incidents.resolve(manager, raised["uid"],
                          summary="A model process exhausted its memory and was restarted; "
                                  "generation recovered at 14:14.")
        s.check("a resolved incident reads resolved, with a time",
                incidents.detail(raised["uid"])["status"] == "resolved"
                and incidents.detail(raised["uid"])["resolved_at"] is not None)
        s.check("and it cannot be reopened — a new one is raised instead",
                isinstance(Suite.raises(incidents.update, manager, raised["uid"],
                                        severity="sev3"), OperationsError))
        s.check("the timeline cannot be rewritten",
                refused("UPDATE incident_events SET detail = 'something else'") is not None)
        s.check("nor can a line be removed while the incident exists",
                refused("DELETE FROM incident_events") is not None)

        s.section("a resolved status and a resolved time cannot disagree")
        s.check("a status of resolved with no time is refused by the database",
                refused("INSERT INTO incidents (title, status, created_by) "
                        "VALUES ('A title long enough to pass', 'resolved', NULL)") is not None)
        s.check("…and a time with no resolved status is refused too",
                refused("INSERT INTO incidents (title, status, resolved_at) "
                        "VALUES ('A title long enough to pass', 'investigating', NOW())")
                is not None)
        s.check("a severity outside the four is refused",
                refused("INSERT INTO incidents (title, severity) "
                        "VALUES ('A title long enough to pass', 'sev9')") is not None)

        # -------------------------------------------------------------------
        s.section("a support case records that access was needed, and is not the access")
        # -------------------------------------------------------------------
        case_manager = staff(fx, engineer, "platform.cases.manage")
        opened = cases.open(case_manager, subject="Cannot open the drafting studio",
                            organization_uid=firm.uid, priority="high")
        s.check("a case can be opened against an organization", bool(opened["uid"]))
        s.check("…with a readable reference",
                re.fullmatch(r"CASE-\d{4}-\d{5}", opened["reference"]) is not None)
        s.check("a case about nobody is refused",
                isinstance(Suite.raises(cases.open, case_manager,
                                        subject="A case about nobody at all"), OperationsError))
        grant_uid = str(fetch_one("SELECT gen_random_uuid()::text AS uid")["uid"])
        cases.update(case_manager, opened["uid"], support_grant_uid=grant_uid,
                     incident=raised["uid"], status="waiting_on_customer")
        got = cases.detail(opened["uid"])
        s.check("the grant that was needed is recorded on the case",
                got["support_grant_uid"] == grant_uid)
        s.check("…and as its own line, so a reader does not have to infer it",
                "support_access_used" in [n["event"] for n in got["notes"]])
        s.check("the case is tied to the incident it turned out to be about",
                got["incident_uid"] == raised["uid"])
        s.check("…and the incident knows how many reported it",
                [c["uid"] for c in incidents.detail(raised["uid"])["cases"]] == [opened["uid"]])
        s.check("resolving an incident does not resolve its cases",
                cases.detail(opened["uid"])["status"] == "waiting_on_customer")
        cases.resolve(case_manager, opened["uid"], summary="Their browser extension was blocking "
                                                           "the editor; disabling it fixed it.")
        s.check("a resolved case reads resolved",
                cases.detail(opened["uid"])["status"] == "resolved")
        s.check("resolving it twice is refused",
                isinstance(Suite.raises(cases.resolve, case_manager, opened["uid"],
                                        summary="Resolving a second time."), OperationsError))
        closed = cases.open(case_manager, subject="A duplicate of the studio report",
                            reporter_email=f"someone.{fx.run}@authz-fixture.madhav.test")
        cases.resolve(case_manager, closed["uid"], summary="Duplicate of the earlier report.",
                      close=True)
        s.check("a case closed rather than resolved is told apart in the record",
                cases.detail(closed["uid"])["status"] == "closed")
        s.check("a note cannot be rewritten",
                refused("UPDATE support_case_notes SET note = 'something else'") is not None)

        s.section("an append-only child does not make its parent undeletable")
        # The fault shipped twice before it was caught, so it is measured here
        # rather than assumed: `ON DELETE CASCADE` is a delete against the
        # child, so a trigger refusing every DELETE would meet the cascade.
        s.check("a case can be deleted, and takes its notes with it",
                refused("DELETE FROM support_cases WHERE case_uid::text = %s",
                        [closed["uid"]]) is None)
        s.check("an incident can be deleted, and takes its timeline with it",
                refused("DELETE FROM incidents WHERE incident_uid::text = %s",
                        [raised["uid"]]) is None)
        s.check("…and no orphan is left behind",
                int(fetch_one("SELECT count(*) AS n FROM incident_events e "
                              "LEFT JOIN incidents i ON i.id = e.incident_id "
                              "WHERE i.id IS NULL")["n"]) == 0)
        s.check("deleting the incident leaves the cases that reported it",
                cases.detail(opened["uid"]) is not None
                and cases.detail(opened["uid"])["incident_uid"] is None)

        # -------------------------------------------------------------------
        s.section("the overview says what it does not know")
        # -------------------------------------------------------------------
        picture = overview.now()
        s.check("it reports whether the dependencies were measured at all",
                "dependencies_measured" in picture)
        s.check("there is no single health score to hide what it summarises",
                not [k for k in picture if "score" in k or k == "healthy"], str(sorted(picture)))
        s.check("what needs attention is a list, empty when nothing does",
                isinstance(picture["needs_attention"], list))
        flagged = [a["kind"] for a in picture["needs_attention"]]
        s.check("a dead letter is something that needs attention",
                ("dead_letter" in flagged) == (picture["dead_letters"] > 0),
                f"{picture['dead_letters']} dead, flagged {flagged}")
        s.check("the queue view counts from the jobs, so a job the queue lost still shows",
                "by_queue" in picture["queues"] and "leases_expired" in picture["queues"])
    finally:
        try:
            if made_jobs:
                execute("DELETE FROM orch_job_events WHERE job_id IN "
                        "(SELECT id FROM orch_jobs WHERE job_uid::text = ANY(%s))", [made_jobs])
                execute("DELETE FROM orch_outbox WHERE job_id IN "
                        "(SELECT id FROM orch_jobs WHERE job_uid::text = ANY(%s))", [made_jobs])
                execute("DELETE FROM orch_jobs WHERE job_uid::text = ANY(%s)", [made_jobs])
            if table_exists("support_cases"):
                execute("DELETE FROM support_cases WHERE organization_id = ANY(%s) "
                        "OR created_by = ANY(%s)",
                        [[o.id for o in fx.orgs], [u.id for u in fx.users]])
            if table_exists("incidents"):
                execute("DELETE FROM incidents WHERE created_by = ANY(%s)",
                        [[u.id for u in fx.users]])
        except Exception as exc:  # noqa: BLE001
            print(f"  (cleanup note: {type(exc).__name__}: {exc})")
        if applied_here:
            for table in TABLES:
                execute(f"DROP TABLE IF EXISTS {table} CASCADE")
            for function in ("fn_incident_events_immutable", "fn_support_case_notes_immutable"):
                execute(f"DROP FUNCTION IF EXISTS {function}() CASCADE")
            print("  (the schema was applied by this suite and has been removed again)")

    s.finish(fx)


if __name__ == "__main__":
    main()
