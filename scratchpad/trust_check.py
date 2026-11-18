"""Reading an audit log is not the same as proving it is intact.

    Backend/.venv/Scripts/python.exe Backend/scratchpad/trust_check.py

The hardest line in this stage is what `platform.audit.read` means. A firm's
audit log records what its people did and to which matters; that is their work.
So what is proved here is that the platform can say "every chain is intact"
without a single audit row of a customer's leaving the database — and that
there is no route which would.

Also:

* **A privacy request is an obligation with a clock**, and the deadline is a
  configured setting rather than a statutory period this repository is in no
  position to state.
* **Erasure cannot be fulfilled from an unverified request.** A request to
  erase somebody else's data is the obvious attack, and identity is its own
  column, its own status and its own check.
* **A refusal must state its ground**, in Python and by a CHECK.
* **The detectors find what the audit stream already recorded** — measured
  against real denials, exports and transfers planted for the purpose — and
  carry no resource id, because a resource id names a matter.
* **They detect; they do not alert**, and every response says so. Three
  compliance controls move from untouched to partly closed, not to closed.
* **The evidence bundle reports its own weakness**: the control register is
  currently built from a cached extraction, and the bundle says so rather than
  presenting the counts as checked.

## About the tables

`schema/platform_privacy.sql` is the user's to apply. If it is not, this suite
applies it, runs, and drops the two tables and the function again — and removes
the one setting it seeds.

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

from authz_fixture import PASSWORD, Fixture, Suite  # noqa: E402

from Backend.authz import registry as R  # noqa: E402
from Backend.db import (as_jsonb, db_cursor, execute, fetch_all, fetch_one,  # noqa: E402
                        init_pool, table_exists, to_jsonable)
from Backend.trust import TrustError, audit, evidence, privacy, security  # noqa: E402

BACKEND = Path(__file__).resolve().parents[1]
SCHEMA = BACKEND / "schema" / "platform_privacy.sql"
TABLES = ("privacy_request_steps", "privacy_requests")

#: Planted on the audit rows the detectors will read, to prove none of it comes
#: back out. A resource id names a matter.
SECRET_RESOURCE = "SECRETMATTERUID"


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


def code_only(source: str) -> str:
    """The source with docstrings and comments stripped, for a content check
    that must not fail on the sentence explaining the rule."""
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


def plant(org_id: int, user_id: int, *, kind: str, count: int) -> None:
    """Real audit rows of the shapes the detectors read.

    Written through `orchestration/audit.py::write`, so they are hash-chained
    like every other row — which also means the integrity check later is
    verifying a chain this suite actually extended.
    """
    from Backend.orchestration import audit as audit_stream

    with db_cursor(commit=True) as cur:
        for _ in range(count):
            if kind == "export":
                audit_stream.write(cur, "EXPORT_CREATED", organization_id=org_id,
                                   actor_id=user_id, resource_type="export",
                                   resource_id=SECRET_RESOURCE, action="export.create",
                                   decision="ALLOW")
            elif kind == "denial":
                audit_stream.write(cur, "ACCESS_DENIED", organization_id=org_id,
                                   actor_id=user_id, resource_type="matter",
                                   resource_id=SECRET_RESOURCE, action="matter.view",
                                   decision="DENY", reason_code="MATTER_ACCESS_REQUIRED")
            else:
                audit_stream.write(cur, "EXTERNAL_LLM_TRANSFER", organization_id=org_id,
                                   actor_id=user_id, resource_type="job",
                                   resource_id=SECRET_RESOURCE, action="llm.transfer",
                                   decision="ALLOW")


def main() -> None:  # noqa: C901 - one suite, read top to bottom
    s = Suite("trust")
    fx = Fixture()
    init_pool()
    applied_here = False

    try:
        # -------------------------------------------------------------------
        s.section("static: reading a chain is not reading a log")
        # -------------------------------------------------------------------
        sources = {name: (BACKEND / "trust" / f"{name}.py").read_text(encoding="utf-8")
                   for name in ("privacy", "security", "audit", "evidence", "router")}
        joined = "\n".join(sources.values())
        # Per module, then joined: concatenating first makes every module
        # docstring but the first a plain expression, which `ast` correctly
        # does not treat as a docstring.
        code = "\n".join(code_only(src) for src in sources.values())
        TENANT = re.compile(r"\bworkspace_(documents|document_chunks|artifacts|sessions|messages|"
                            r"matters|events|practice_items)\b")
        s.check("nothing in trust reads a workspace table or imports a matter module",
                not TENANT.search(code) and "Backend.casespace" not in code)
        # The one that matters: a surface that selected audit rows for an
        # arbitrary tenant would be a way to read a firm's whole history.
        s.check("no query selects audit rows for an arbitrary organization",
                "FROM audit_events" not in sources["privacy"]
                and "e.organization_id = %s" not in sources["audit"].replace(
                    "WHERE e.organization_id = %s", "WHERE e.organization_id = PLATFORM"),
                "audit.py scopes its only row read to the platform context")
        s.check("the platform's own events are read by the platform context, not by a filter "
                "somebody could get wrong",
                "_platform_org()" in sources["audit"] and "platform_id" in sources["audit"])
        s.check("the detectors read reason codes and counts, never the resource that was refused",
                "e.resource_id" not in code_only(sources["security"]))
        s.check("…and the audit surface shows a resource only on the platform's own chain",
                code_only(sources["audit"]).count("e.resource_id") == 1)
        s.check("every action that takes an actor goes through sensitive.perform",
                not [m.group(1) for name in ("privacy", "security")
                     for m in re.finditer(r"^def (?!_)([a-z_]+)\(actor", sources[name], re.M)
                     if "sensitive.perform(" not in sources[name][m.start():
                                                                  sources[name].find("\ndef ", m.start() + 1)]],
                "")
        s.check("and the precondition refuses on permission before naming a schema file",
                "sensitive.gate(actor, capability)" in sources["privacy"])

        s.section("the registry says what each of these needs")
        s.check("closing a privacy request needs step-up and a second person",
                "platform.privacy.decide" in R.PLATFORM_STEP_UP
                and "platform.privacy.decide" in R.PLATFORM_NEEDS_APPROVAL)
        # Working a request has to be fast: the response clock starts when the
        # person asks, and a request nobody can log is a request nobody can
        # answer. The weight is on the irreversible half, not on the filing.
        s.check("…and logging or working one does not, because the clock is already running",
                "platform.privacy.manage" not in R.PLATFORM_STEP_UP
                and "platform.privacy.manage" not in R.PLATFORM_NEEDS_APPROVAL)
        s.check("taking evidence out needs step-up, because that is itself worth recording",
                "platform.audit.export" in R.PLATFORM_STEP_UP)
        s.check("clearing a lockout needs step-up",
                "platform.security.restrict" in R.PLATFORM_STEP_UP)
        s.check("reading is not writing: all four read capabilities are separate",
                {"platform.privacy.read", "platform.security.read", "platform.audit.read"}
                <= set(R.PLATFORM_CAPABILITIES))
        s.check("…and every one of them needs an explicit grant",
                {"platform.privacy.read", "platform.privacy.manage", "platform.privacy.decide",
                 "platform.security.read", "platform.security.restrict", "platform.audit.read",
                 "platform.audit.export"}
                <= set(R.PLATFORM_GRANTED_CAPABILITIES))

        s.section("the detectors name the controls they partly answer")
        register = (BACKEND / "compliance" / "CONTROL_REGISTER.md").read_text(encoding="utf-8")
        for control in ("MON-001", "MON-002", "MON-010"):
            s.check(f"{control} is a gap the register lists",
                    control in register)
            s.check(f"…and a detector names it",
                    any(spec["control"] == control for spec in security.DETECTORS.values()))
        s.check("and the paging half is said to be still open, on every response",
                "pages anybody" in security.PAGING_NOTE
                and "not implemented" in security.PAGING_NOTE)

        # -------------------------------------------------------------------
        s.section("setup: a tenant, and the signals it generated")
        # -------------------------------------------------------------------
        boss = fx.user("Boss")
        officer = fx.user("Officer")
        fx.platform_staff(officer, "admin")
        firm = fx.firm("Trust Firm", owner=boss)
        plant(firm.id, boss.id, kind="export", count=12)
        plant(firm.id, boss.id, kind="denial", count=18)
        plant(firm.id, boss.id, kind="external", count=120)

        privacy_officer = staff(fx, officer, "platform.privacy.manage")
        privacy_decider = staff(fx, officer, "platform.privacy.manage", "platform.privacy.decide")
        security_officer = staff(fx, officer, "platform.security.restrict")
        auditor = staff(fx, officer, "platform.audit.export")

        if not table_exists("privacy_requests"):
            err = Suite.raises(privacy.log, privacy_officer, kind="erasure",
                               subject_email=f"asker.{fx.run}@authz-fixture.madhav.test")
            s.check("without the schema, logging a request answers 501 and names the file",
                    isinstance(err, TrustError) and err.status == 501
                    and "platform_privacy.sql" in str(err), str(err))
            s.check("…and the security and audit surfaces work anyway, because they read tables "
                    "that already exist",
                    security.findings()["configured"] is True
                    and audit.integrity()["configured"] is True)
            execute(SCHEMA.read_text(encoding="utf-8"))
            applied_here = True
            execute(SCHEMA.read_text(encoding="utf-8"))
            s.check("the schema applies, twice", table_exists("privacy_requests"))
        else:
            s.check("the schema is already applied, so the real tables are used", True)

        # -------------------------------------------------------------------
        s.section("the detectors find what was already recorded")
        # -------------------------------------------------------------------
        found = security.findings(hours=24)
        by_detector = {f["detector"]: f for f in found["findings"]
                       if f.get("organization") == firm.name}
        s.check("mass exports are found", "mass_download" in by_detector,
                str(sorted({f["detector"] for f in found["findings"]})))
        s.check("…with the count that was planted",
                int(by_detector["mass_download"]["count"]) >= 12)
        s.check("repeated refusals at a boundary are found",
                "cross_matter_probing" in by_detector)
        s.check("…and name the reason code, which is the signal",
                "MATTER_ACCESS_REQUIRED" in by_detector["cross_matter_probing"]["reason_codes"])
        s.check("unusual external volume is found", "external_volume" in by_detector)
        blob = json.dumps(to_jsonable(found), default=str)
        s.check("and no finding carries the resource that was refused",
                SECRET_RESOURCE not in blob)
        s.check("each finding names the control it partly answers",
                {f["control"] for f in found["findings"] if f["control"]}
                >= {"MON-001", "MON-002", "MON-010"})
        s.check("every detector reports the threshold it used, so a count can be judged",
                all(f.get("threshold") for f in found["findings"]))
        s.check("nothing was stored — the findings are computed from the audit stream",
                not table_exists("security_findings"))

        s.section("lockouts, and the one action that only lifts")
        execute("UPDATE user_credentials SET failed_attempts = 5, "
                "locked_until = NOW() + INTERVAL '1 hour' WHERE user_id = %s", [boss.id])
        locked = security.lockouts()
        s.check("a locked account is listed",
                boss.uid in [a["user_uid"] for a in locked["accounts"]])
        s.check("throttled addresses are counted, not listed",
                "addresses_throttled" in locked and "addresses" not in locked)
        s.check("…and it says why that is",
                "cannot be read back" in locked["addresses_note"])
        err = Suite.raises(security.clear_lockout, security_officer, boss.uid,
                           reason="Clearing a lockout without proving who is asking.")
        s.check("clearing a lockout without a credential is refused",
                err is not None, f"{type(err).__name__}: {err}")
        security.clear_lockout(security_officer, boss.uid, password=PASSWORD,
                               reason="The firm's owner called; it was their own mistyped password.")
        s.check("the lockout is cleared",
                fetch_one("SELECT locked_until FROM user_credentials WHERE user_id = %s",
                          [boss.id])["locked_until"] is None)
        s.check("clearing one that is not locked is refused",
                isinstance(Suite.raises(security.clear_lockout, security_officer, boss.uid,
                                        password=PASSWORD,
                                        reason="Checking that a second clear is refused."),
                           TrustError))
        execute("UPDATE app_users SET status = 'suspended' WHERE id = %s", [boss.id])
        execute("UPDATE user_credentials SET failed_attempts = 5, "
                "locked_until = NOW() + INTERVAL '1 hour' WHERE user_id = %s", [boss.id])
        out = security.clear_lockout(security_officer, boss.uid, password=PASSWORD,
                                     reason="Clearing the lockout on a suspended account.")
        s.check("clearing a lockout does not lift a suspension",
                fetch_one("SELECT status FROM app_users WHERE id = %s",
                          [boss.id])["status"] == "suspended")
        s.check("…and the response says so rather than letting it read as restored",
                "suspended" in out["note"])
        execute("UPDATE app_users SET status = 'active' WHERE id = %s", [boss.id])

        # -------------------------------------------------------------------
        s.section("a privacy request is an obligation with a clock")
        # -------------------------------------------------------------------
        asked = privacy.log(privacy_officer, kind="erasure",
                            subject_email=f"asker.{fx.run}@authz-fixture.madhav.test",
                            organization_uid=firm.uid)
        s.check("it is logged with a deadline", asked["due_at"] is not None)
        s.check("…computed from the configured window", asked["response_days"] == privacy.response_days())
        s.check("…and the window is said to be a policy, not a statutory period",
                "not a statutory period" in asked["response_days_note"])
        s.check("the request names what answers it, so nobody reinvents the work",
                "exports" in asked["answered_by"] or "deletion" in asked["answered_by"])

        # The most important thing this table must not do: prevent the erasure
        # it records. `subject_user_id` is ON DELETE SET NULL and
        # `privacy_has_a_subject` needs one of the two columns set, so a
        # request logged with only an account id leaves the CHECK
        # unsatisfiable the moment that account is erased, and the delete is
        # refused. `log` snapshots the address for exactly this reason.
        # A bare row rather than `fx.user()`, because this check ends by
        # deleting the account and the fixture's own cleanup would then be
        # unable to find the workspace and contract it had created for it.
        with db_cursor(commit=True) as cur:
            cur.execute(
                "INSERT INTO app_users (email, full_name, status) "
                "VALUES (%s, 'A Leaver', 'active') RETURNING id, user_uid::text AS uid",
                [f"leaver.{fx.run}@authz-fixture.madhav.test"])
            leaver = dict(cur.fetchone())
        by_account = privacy.log(privacy_officer, kind="erasure",
                                 subject_user_uid=leaver["uid"])
        snapshot = fetch_one(
            "SELECT subject_email FROM privacy_requests WHERE request_uid::text = %s",
            [by_account["uid"]])
        s.check("a request naming only an account still records the address",
                bool(snapshot and snapshot["subject_email"]), str(snapshot))
        s.check("…so erasing that account is not blocked by the record of its own request",
                refused("DELETE FROM app_users WHERE id = %s", [leaver["id"]]) is None)
        s.check("…and the request still says who asked, with the account gone",
                (fetch_one("SELECT subject_email, subject_user_id FROM privacy_requests "
                           "WHERE request_uid::text = %s", [by_account["uid"]]) or {})
                .get("subject_email") is not None)
        got = privacy.detail_of(asked["uid"])
        s.check("identity is unverified until it is verified",
                got["status"] == "identity_unverified")
        err = Suite.raises(privacy.close, privacy_decider, asked["uid"], status="fulfilled",
                           note="Erased everything we hold.")
        s.check("an unverified request cannot be fulfilled",
                isinstance(err, TrustError) and err.status == 409, str(err))
        s.check("…and the refusal says what that would mean",
                "somebody else's data" in str(err))
        privacy.verify_identity(privacy_officer, asked["uid"], how="email")
        s.check("verifying moves it to received",
                privacy.detail_of(asked["uid"])["status"] == "received")
        s.check("verifying twice is refused",
                isinstance(Suite.raises(privacy.verify_identity, privacy_officer, asked["uid"],
                                        how="manual"), TrustError))

        s.section("…and its steps name work done elsewhere")
        privacy.step(privacy_officer, asked["uid"], name="exported",
                     detail="Scoped export built for the subject.",
                     evidence_kind="export_job", evidence_uid=secrets.token_hex(8))
        privacy.step(privacy_officer, asked["uid"], name="erased",
                     evidence_kind="deletion_request", evidence_uid=secrets.token_hex(8))
        got = privacy.detail_of(asked["uid"])
        s.check("the steps are kept, in order",
                [p["step"] for p in got["steps"]]
                == ["logged", "identity_verified", "exported", "erased"],
                str([p["step"] for p in got["steps"]]))
        s.check("…and each names the work that proves it",
                all(p["evidence_uid"] for p in got["steps"] if p["step"] in ("exported", "erased")))
        s.check("logging a step moves the request into progress",
                got["status"] == "in_progress")
        s.check("a blocked step with no reason is refused",
                isinstance(Suite.raises(privacy.step, privacy_officer, asked["uid"],
                                        name="search_index", state="blocked"), TrustError))
        s.check("a step cannot be rewritten",
                refused("UPDATE privacy_request_steps SET detail = 'something else'") is not None)

        s.section("closing: a refusal states its ground, and erasure needs two people")
        s.check("somebody who may work a request may not close one",
                Suite.raises(privacy.close, privacy_officer, asked["uid"], status="withdrawn",
                             note="Closing without the deciding capability.") is not None)
        err = Suite.raises(privacy.close, privacy_decider, asked["uid"], status="refused",
                           note="no")
        s.check("a refusal with no stated ground is refused",
                isinstance(err, TrustError) and "stated ground" in str(err), str(err))
        s.check("…and the database refuses it too",
                refused("INSERT INTO privacy_requests (kind, subject_email, status, due_at, "
                        "closed_at) VALUES ('access', 'x@y.test', 'refused', "
                        "NOW() + INTERVAL '30 days', NOW())") is not None)
        s.check("a closed status with no closing time is refused",
                refused("INSERT INTO privacy_requests (kind, subject_email, status, due_at) "
                        "VALUES ('access', 'x@y.test', 'fulfilled', NOW() + INTERVAL '30 days')")
                is not None)
        s.check("a request about nobody is refused",
                refused("INSERT INTO privacy_requests (kind, status, due_at) "
                        "VALUES ('access', 'received', NOW() + INTERVAL '30 days')") is not None)
        err = Suite.raises(privacy.close, privacy_decider, asked["uid"], status="fulfilled",
                           note="Everything we hold about them has been removed.",
                           password=PASSWORD)
        s.check("fulfilling needs a second person, so it is refused while approvals are not "
                "configured", err is not None, f"{type(err).__name__}: {err}")
        s.check("…and the request is still open",
                privacy.detail_of(asked["uid"])["status"] == "in_progress")

        summary = privacy.summary()
        s.check("the obligation picture counts what is open", int(summary["open"]) >= 1)
        s.check("…and says the window is a configured policy",
                "does not state how long the law allows" in summary["response_days_note"])

        # -------------------------------------------------------------------
        s.section("the chain is proved intact without being read")
        # -------------------------------------------------------------------
        integrity = audit.integrity()
        s.check("every chain was recomputed", int(integrity["chains"]) >= 1)
        # The finding this surface exists for: a *live* workspace whose chain
        # does not verify. A chain left behind by a removed organization is
        # reported apart, because rows going with the organization is the
        # commonest reason one fails and it is not tampering by anybody.
        s.check("every live workspace's chain holds", int(integrity["broken"]) == 0,
                str([x["organization"] for x in integrity["tenants"]
                     if not x["intact"] and x["organization_exists"]])[:200])
        s.check("…and a chain whose organization is gone is counted apart, not summed into a "
                "number nobody can act on",
                "broken_orphaned" in integrity
                and all(x["organization_exists"] is False for x in integrity["tenants"]
                        if not x["intact"]))
        s.check("…and the note says why a chain with rows missing cannot verify",
                "removing a row is tampering" in integrity["note"])
        s.check("the firm's own chain was checked",
                any(t["organization_uid"] == firm.uid and t["checked"] > 0
                    for t in integrity["tenants"]))
        blob = json.dumps(to_jsonable(integrity), default=str)
        s.check("and not one audit row came out with it", SECRET_RESOURCE not in blob)
        s.check("the platform's own chain is reported apart from the tenants",
                "platform" in integrity)
        s.check("it says what it did and did not read",
                "No audit content is read out" in integrity["note"])

        s.section("…and tampering is already proved caught, elsewhere")
        # `orchestration_trust_check` tampers with a row inside a transaction it
        # rolls back and asserts `verify_chain` names that exact row. Repeating
        # it here would be a second copy of the same proof, and a worse one:
        # this suite would have to defeat the immutability trigger to do it.
        trust_suite = (BACKEND / "scratchpad" / "orchestration_trust_check.py").read_text(
            encoding="utf-8")
        s.check("the tampered-row proof exists and is not duplicated here",
                "tampered[\"first_bad_id\"] == target" in trust_suite
                and "session_replication_role" not in sources["audit"])
        s.check("and the table itself refuses an edit, so tampering needs more than SQL",
                refused("UPDATE audit_events SET event_type = 'TAMPERED' WHERE id = "
                        "(SELECT min(id) FROM audit_events)") is not None)

        s.section("staff actions are readable; a customer's own history is not")
        staff_rows = audit.about_account(boss.uid)
        s.check("what staff did to an account is readable",
                "PLATFORM_LOCKOUT_CLEARED" in [r["event_type"] for r in staff_rows],
                str([r["event_type"] for r in staff_rows]))
        s.check("…and only the event types the Command Center writes",
                set(r["event_type"] for r in staff_rows) <= set(audit.STAFF_EVENTS))
        s.check("the planted customer events are not among them",
                "EXPORT_CREATED" not in [r["event_type"] for r in staff_rows])
        platform_rows = audit.platform_events(limit=20)
        s.check("the platform's own chain is readable",
                isinstance(platform_rows["results"], list))
        s.check("and the firm's rows are not in it",
                not [r for r in platform_rows["results"]
                     if r.get("resource_id") == SECRET_RESOURCE])

        # -------------------------------------------------------------------
        s.section("the evidence bundle, including what is wrong with it")
        # -------------------------------------------------------------------
        err = Suite.raises(evidence.bundle, staff(fx, officer, "platform.audit.read"),
                           reason="Trying to export evidence without the export capability.")
        s.check("producing it needs the export capability, not the read one",
                err is not None, f"{type(err).__name__}: {err}")
        err = Suite.raises(evidence.bundle, auditor,
                           reason="A customer's security team asked what we do about retention.")
        s.check("…and step-up, so it is refused without a credential",
                err is not None, f"{type(err).__name__}: {err}")
        assembled = evidence._assemble()
        s.check("it says it contains no customer data",
                assembled["contains_customer_data"] is False)
        s.check("…and it does not", SECRET_RESOURCE not in json.dumps(
            to_jsonable(assembled), default=str))
        s.check("it carries the control register's own counts",
                int(assembled["control_register"]["states"].get("Implemented", 0)) > 0)
        s.check("…and reports that the register is not a verified build, rather than smoothing "
                "it over",
                assembled["control_register"]["verified_build"] is False
                and "cached extraction" in assembled["control_register"]["note"])
        s.check("it reports every live chain as intact, or says how many are not",
                assembled["audit"]["all_live_chains_intact"] is True)
        s.check("…and carries the orphaned ones through rather than folding them into a clean "
                "total that hides them",
                "broken_orphaned" in assembled["audit"])
        s.check("it names every store of data from the map the build is held to",
                int(assembled["data_map"]["count"]) > 100)
        s.check("…and every outside service that can be configured",
                int(assembled["processors"]["count"]) > 0)
        s.check("the retention windows are the settings actually in force",
                "privacy.response_days" in assembled["retention_settings"])
        s.check("and the monitoring gaps are named as partly open, not closed",
                "partly open" in assembled["known_gaps_note"]
                and "MON-001" in assembled["known_gaps_note"])
    finally:
        try:
            execute("UPDATE app_users SET status = 'active' WHERE id = ANY(%s)",
                    [[u.id for u in fx.users]])
            if table_exists("privacy_requests"):
                execute("DELETE FROM privacy_requests WHERE logged_by = ANY(%s)",
                        [[u.id for u in fx.users]])
        except Exception as exc:  # noqa: BLE001
            print(f"  (cleanup note: {type(exc).__name__}: {exc})")
        if applied_here:
            for table in TABLES:
                execute(f"DROP TABLE IF EXISTS {table} CASCADE")
            execute("DROP FUNCTION IF EXISTS fn_privacy_request_steps_immutable() CASCADE")
            execute("DELETE FROM platform_settings WHERE key = 'privacy.response_days'")
            print("  (the schema was applied by this suite and has been removed again)")

    s.finish(fx)


if __name__ == "__main__":
    main()
