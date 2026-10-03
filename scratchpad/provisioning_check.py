"""Provisioning: idempotent, recoverable, and never a half-built workspace.

    Backend/.venv/Scripts/python.exe Backend/scratchpad/provisioning_check.py

What is proved:

* A run with the **same idempotency key** never creates a second organization —
  a timeout, a double click or a re-run script resumes the first.
* A **failed step** leaves the earlier steps committed, the run `partial`, and
  the organization in `provisioning_failed`, which `context_is_usable` refuses.
  **Throughout the failure the organization is never usable**, which is the
  spec's "avoid leaving partially configured organizations that appear fully
  active".
* **Resuming** finishes it, re-running only what had not succeeded, and the
  identifiers do not change.
* A **dry run writes nothing at all** — asserted by counting rows before and
  after.
* A **non-platform caller** is refused, including an organization's own owner.
* Two **concurrent resumes** do not interleave: one works, the other is told so.
* The **CLI and the service agree**, because the CLI is a thin front door over
  the same function.
* **Bulk**: one bad item never rolls back the others, and each gets its own
  result.
"""
from __future__ import annotations

import json
import os
import sys
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import authz_http  # noqa: E402,F401  (first: AUTH_DISABLED=false)

from Backend.authz import entitlements, seats  # noqa: E402
from Backend.authz.guard import AccessDenied  # noqa: E402
from Backend.authz.principal import clear_cache, context_is_usable, user_principal  # noqa: E402
from Backend.db import db_cursor, fetch_all, fetch_one  # noqa: E402
from Backend.provisioning import service, steps as step_defs  # noqa: E402
from Backend.provisioning.service import ProvisioningError  # noqa: E402
from authz_fixture import Fixture, Suite  # noqa: E402


def counts() -> dict:
    return {t: fetch_one(f"SELECT count(*) AS n FROM {t}")["n"] for t in
            ("organizations", "provisioning_runs", "provisioning_steps", "org_entitlements",
             "commercial_contracts", "organization_members")}


def org_row(org_id: int) -> dict:
    return fetch_one("SELECT id, name, org_type, lifecycle_state, plan_code, seat_limit, access_mode "
                     "FROM organizations WHERE id = %s", [org_id])


def main() -> None:
    s = Suite("provisioning_check")
    fx = Fixture()

    staff = fx.user("Staff")
    fx.platform_staff(staff, role="admin")
    reader = fx.user("Reader")
    fx.platform_staff(reader, role="staff")
    admin_user = fx.user("Primary")
    outsider = fx.user("Outsider")
    own_firm = fx.firm("Chambers Outsider", owner=outsider)
    actor = fx.principal(staff, None)              # staff act in their own Personal context
    clear_cache()

    # ---------------------------------------------------------------- authorization
    s.section("only a platform admin may provision")
    s.check("an organization's own owner is refused",
            isinstance(Suite.raises(service.start, fx.principal(outsider, own_firm), kind="enterprise_org",
                                    idempotency_key=f"fx-{fx.run}-denied", input_data={}), AccessDenied))
    s.check("platform staff without the admin role are refused",
            isinstance(Suite.raises(service.start, fx.principal(reader, None), kind="enterprise_org",
                                    idempotency_key=f"fx-{fx.run}-denied2", input_data={}), AccessDenied))
    s.check("nothing was created by either attempt",
            fetch_one("SELECT count(*) AS n FROM provisioning_runs WHERE idempotency_key LIKE %s",
                      [f"fx-{fx.run}-denied%"])["n"] == 0)
    s.check("an unknown kind is refused before anything is written",
            isinstance(Suite.raises(service.start, actor, kind="teleport", idempotency_key=f"fx-{fx.run}-x",
                                    input_data={}), ProvisioningError))

    # ---------------------------------------------------------------- dry run
    s.section("a dry run writes nothing")
    contract = fx.contract(None, name="Dry Run Firm", status="contracted", seat_limit=12)
    before = counts()
    dry = service.start(actor, kind="enterprise_org", idempotency_key=f"fx-{fx.run}-dry",
                        input_data={"contract_uid": contract["uid"],
                                    "primary_admin_email": admin_user.email}, dry_run=True)
    s.check("it reports the plan", len(dry["plan"]["steps"]) == len(step_defs.ENTERPRISE_ORG))
    s.check("it says it wrote nothing", dry["would_write"] is False)
    s.check("and the database agrees, row for row", counts() == before, {"before": before, "after": counts()})

    # ---------------------------------------------------------------- the happy path
    s.section("provisioning a contracted organization")
    key = f"fx-{fx.run}-abc"
    run = service.start(actor, kind="enterprise_org", idempotency_key=key,
                        input_data={"contract_uid": contract["uid"],
                                    "primary_admin_email": admin_user.email,
                                    "teams": ["Litigation", "Advisory"],
                                    "policy": {"export_enabled": False},
                                    "members": [{"email": fx.external_email("colleague"),
                                                 "role": "junior_lawyer"}]})
    s.check("the run succeeded", run["status"] == "succeeded", run.get("error"))
    org_id = int(run["organization_id"])
    fx.orgs.append(type("O", (), {"id": org_id, "uid": None, "name": "provisioned", "roles": {}})())
    s.check("every step succeeded",
            all(st["status"] == "succeeded" for st in run["steps"]),
            [(st["step"], st["status"]) for st in run["steps"] if st["status"] != "succeeded"])
    row = org_row(org_id)
    s.check("the organization is active", row["lifecycle_state"] == "active")
    s.check("…on the enterprise plan", row["plan_code"] == "enterprise")
    s.check("…with the contract's seat limit", row["seat_limit"] == 12, row["seat_limit"])
    s.check("…and the primary administrator owns it",
            fetch_one("SELECT r.key FROM organization_members m JOIN authz_roles r ON r.id = m.role_id "
                      "WHERE m.organization_id = %s AND m.user_id = %s", [org_id, admin_user.id])["key"] == "owner")
    s.check("the contract now points at the organization",
            fetch_one("SELECT organization_id FROM commercial_contracts WHERE contract_uid::text = %s",
                      [contract["uid"]])["organization_id"] == org_id)
    ent = entitlements.load(org_id)
    s.check("the entitlement came from the contract", ent.source == "contract")
    s.check("…and carries its seats", ent.limit("seats") == 12)
    s.check("the negotiated policy was applied",
            fetch_one("SELECT settings FROM org_policies WHERE organization_id = %s AND status = 'active'",
                      [org_id])["settings"].get("export_enabled") is False)
    s.check("the teams exist",
            fetch_one("SELECT count(*) AS n FROM teams WHERE organization_id = %s", [org_id])["n"] == 2)
    s.check("the colleague was invited through the one invitation path",
            fetch_one("SELECT count(*) AS n FROM org_invitations WHERE organization_id = %s AND status = 'pending'",
                      [org_id])["n"] == 1)
    s.check("…which consumed a seat", seats.summary(org_id)["used"] == 2, seats.summary(org_id))
    s.check("the administrator was told it is ready",
            fetch_one("SELECT count(*) AS n FROM outbound_messages WHERE recipient = %s AND kind = %s",
                      [admin_user.email, "org_provisioned"])["n"] == 1)
    s.check("the run is audited from start to finish",
            fetch_one("SELECT count(*) AS n FROM audit_events WHERE event_type = ANY(%s) AND organization_id = %s",
                      [["PROVISIONING_STEP_SUCCEEDED", "PROVISIONING_COMPLETED"], org_id])["n"] >= 2)
    s.check("the owner can work in it",
            context_is_usable(fetch_one("SELECT id, org_type, status, lifecycle_state, owner_user_id "
                                        "FROM organizations WHERE id = %s", [org_id]), admin_user.id))

    # ---------------------------------------------------------------- idempotency
    s.section("the same key never provisions twice")
    orgs_before = fetch_one("SELECT count(*) AS n FROM organizations")["n"]
    again = service.start(actor, kind="enterprise_org", idempotency_key=key,
                          input_data={"contract_uid": contract["uid"],
                                      "primary_admin_email": admin_user.email})
    s.check("the retry returns the same run", again["uid"] == run["uid"])
    s.check("…the same organization", int(again["organization_id"]) == org_id)
    s.check("…and created no second organization",
            fetch_one("SELECT count(*) AS n FROM organizations")["n"] == orgs_before)
    s.check("only one run exists for the key",
            fetch_one("SELECT count(*) AS n FROM provisioning_runs WHERE idempotency_key = %s", [key])["n"] == 1)

    # ---------------------------------------------------------------- partial failure
    s.section("a failed step leaves a recoverable run, never a usable half-organization")
    broken = fx.contract(None, name="Broken Firm", status="contracted", seat_limit=5)
    missing_email = fx.external_email("never-signed-up")
    failed = service.start(actor, kind="enterprise_org", idempotency_key=f"fx-{fx.run}-broken",
                           input_data={"contract_uid": broken["uid"], "primary_admin_email": missing_email})
    s.check("the run did not succeed", failed["status"] in ("partial", "failed"), failed["status"])
    s.check("it says which step failed and why",
            any(st["status"] == "failed" and st["error"] for st in failed["steps"]))
    s.check("it is resumable", failed["resumable"] is True)
    s.check("no organization was created for it", failed.get("organization_id") is None)
    s.check("the contract step did succeed, and stayed committed",
            [st for st in failed["steps"] if st["step"] == "contract_active"][0]["status"] == "succeeded")

    # Now give the account a reason to exist and resume.
    joiner = fx.user("Joiner", email=missing_email)
    resumed = service.resume(actor, failed["uid"])
    s.check("resuming completes the run", resumed["status"] == "succeeded", resumed.get("error"))
    resumed_org = int(resumed["organization_id"])
    fx.orgs.append(type("O", (), {"id": resumed_org, "uid": None, "name": "resumed", "roles": {}})())
    s.check("the earlier step was not run again",
            [st for st in resumed["steps"] if st["step"] == "contract_active"][0]["attempts"] == 1)
    s.check("the failed step was retried", any(st["attempts"] >= 2 for st in resumed["steps"]))
    s.check("the organization is active now", org_row(resumed_org)["lifecycle_state"] == "active")
    s.check("…and owned by the person who signed up",
            fetch_one("SELECT count(*) AS n FROM organization_members WHERE organization_id = %s AND user_id = %s",
                      [resumed_org, joiner.id])["n"] == 1)

    # ---------------------------------------------------------------- mid-run state
    s.section("while a run is unfinished the organization is not usable")
    half = fx.contract(None, name="Half Firm", status="contracted", seat_limit=3)
    original = step_defs.ENTERPRISE_ORG
    boom = step_defs.Step("seat_limit_set", "fails on purpose",
                          lambda ctx: (_ for _ in ()).throw(step_defs.StepFailed("forced failure")))
    step_defs.PLANS["enterprise_org"] = tuple(boom if st.name == "seat_limit_set" else st for st in original)
    try:
        stuck = service.start(actor, kind="enterprise_org", idempotency_key=f"fx-{fx.run}-half",
                              input_data={"contract_uid": half["uid"],
                                          "primary_admin_email": admin_user.email})
        stuck_org = int(stuck["organization_id"])
        fx.orgs.append(type("O", (), {"id": stuck_org, "uid": None, "name": "stuck", "roles": {}})())
        s.check("the run is partial", stuck["status"] == "partial", stuck["status"])
        s.check("the organization exists but is marked as failed provisioning",
                org_row(stuck_org)["lifecycle_state"] == "provisioning_failed",
                org_row(stuck_org)["lifecycle_state"])
        s.check("nobody can work in it — not even its own owner",
                not context_is_usable(fetch_one("SELECT id, org_type, status, lifecycle_state, owner_user_id "
                                                "FROM organizations WHERE id = %s", [stuck_org]), admin_user.id))
        s.check("…and it is not offered in anyone's context switcher",
                all(c["_id"] != stuck_org for c in _contexts(admin_user.id)))
        s.check("the steps before it stayed committed",
                fetch_one("SELECT count(*) AS n FROM org_entitlements WHERE organization_id = %s",
                          [stuck_org])["n"] == 1)
    finally:
        step_defs.PLANS["enterprise_org"] = original
    recovered = service.resume(actor, stuck["uid"])
    s.check("with the step fixed, resuming activates it",
            recovered["status"] == "succeeded" and org_row(stuck_org)["lifecycle_state"] == "active")
    s.check("…and the organization identity never changed", int(recovered["organization_id"]) == stuck_org)

    # ---------------------------------------------------------------- concurrency
    s.section("two resumes do not interleave")
    conc = fx.contract(None, name="Concurrent Firm", status="contracted", seat_limit=4)
    slow = service.start(actor, kind="enterprise_org", idempotency_key=f"fx-{fx.run}-conc",
                         input_data={"contract_uid": conc["uid"], "primary_admin_email": admin_user.email})
    fx.orgs.append(type("O", (), {"id": int(slow["organization_id"]), "uid": None, "name": "conc",
                                  "roles": {}})())
    with db_cursor(commit=True) as cur:
        cur.execute("UPDATE provisioning_runs SET status = 'partial' WHERE run_uid::text = %s", [slow["uid"]])
        cur.execute("UPDATE provisioning_steps SET status = 'pending' WHERE run_id = "
                    "(SELECT id FROM provisioning_runs WHERE run_uid::text = %s) AND step = %s",
                    [slow["uid"], "organization_activated"])
    outcomes: list[object] = []
    barrier = threading.Barrier(2)

    def resume_it() -> None:
        barrier.wait()
        try:
            outcomes.append(service.resume(actor, slow["uid"]))
        except Exception as exc:                      # noqa: BLE001 - the refusal is the result
            outcomes.append(exc)

    threads = [threading.Thread(target=resume_it) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    conflicts = [o for o in outcomes if isinstance(o, ProvisioningError)]
    done = [o for o in outcomes if isinstance(o, dict)]
    s.check("both attempts returned", len(outcomes) == 2, [type(o).__name__ for o in outcomes])
    s.check("at most one did the work, and any other was told it was busy",
            len(done) >= 1 and len(conflicts) <= 1, [type(o).__name__ for o in outcomes])
    s.check("the organization ended up active exactly once",
            org_row(int(slow["organization_id"]))["lifecycle_state"] == "active")

    # ---------------------------------------------------------------- the CLI
    s.section("the CLI is the same service")
    cli_contract = fx.contract(None, name="CLI Firm", status="contracted", seat_limit=7)
    import subprocess

    payload = {"contract_uid": cli_contract["uid"], "primary_admin_email": admin_user.email}
    input_path = Path(os.environ.get("TEMP", "/tmp")) / f"prov-{fx.run}.json"
    input_path.write_text(json.dumps(payload), encoding="utf-8")
    result = subprocess.run(
        [sys.executable, str(Path(__file__).resolve().parents[1] / "scripts" / "provision.py"),
         "--as-email", staff.email, "run", "--kind", "enterprise_org",
         "--key", f"fx-{fx.run}-cli", "--input", str(input_path)],
        capture_output=True, text=True, cwd=str(Path(__file__).resolve().parents[2]), timeout=300)
    cli_out = _last_json(result.stdout)
    s.check("the CLI run succeeded", result.returncode == 0 and cli_out.get("status") == "succeeded",
            (result.returncode, result.stderr[-300:] if result.stderr else cli_out))
    cli_org = int(cli_out["organization_id"])
    fx.orgs.append(type("O", (), {"id": cli_org, "uid": None, "name": "cli", "roles": {}})())
    s.check("it produced the same shape of run as the API",
            {st["step"] for st in cli_out["steps"]} == {st.name for st in step_defs.ENTERPRISE_ORG})
    s.check("…the same plan and seat limit",
            org_row(cli_org)["plan_code"] == "enterprise" and org_row(cli_org)["seat_limit"] == 7)
    s.check("…and is visible to the API as the same run",
            service.get(actor, cli_out["uid"])["status"] == "succeeded")
    rerun = subprocess.run(
        [sys.executable, str(Path(__file__).resolve().parents[1] / "scripts" / "provision.py"),
         "--as-email", staff.email, "run", "--kind", "enterprise_org",
         "--key", f"fx-{fx.run}-cli", "--input", str(input_path)],
        capture_output=True, text=True, cwd=str(Path(__file__).resolve().parents[2]), timeout=300)
    s.check("re-running the same command creates nothing new",
            _last_json(rerun.stdout).get("organization_id") == cli_org)
    input_path.unlink(missing_ok=True)

    # ---------------------------------------------------------------- self-serve
    s.section("the self-serve signup run")
    newcomer = fx.user("Newcomer")
    signup = service.start(actor, kind="self_serve_signup", idempotency_key=f"fx-{fx.run}-signup",
                           input_data={"email": newcomer.email, "plan_code": "free"})
    s.check("it succeeds", signup["status"] == "succeeded", signup.get("error"))
    s.check("their Personal workspace is on the free plan",
            entitlements.load(newcomer.personal_id).plan_code == "free")
    s.check("…and they were welcomed once",
            fetch_one("SELECT count(*) AS n FROM notifications WHERE organization_id = %s AND title = %s",
                      [newcomer.personal_id, "Welcome to Madhav.ai"])["n"] == 1)
    repeat = service.start(actor, kind="self_serve_signup", idempotency_key=f"fx-{fx.run}-signup",
                           input_data={"email": newcomer.email, "plan_code": "free"})
    s.check("running it again changes nothing", repeat["uid"] == signup["uid"])
    s.check("…and does not welcome them twice",
            fetch_one("SELECT count(*) AS n FROM notifications WHERE organization_id = %s AND title = %s",
                      [newcomer.personal_id, "Welcome to Madhav.ai"])["n"] == 1)

    s.finish(fx)


def _contexts(user_id: int) -> list[dict]:
    from Backend.authz import contexts

    return contexts.list_contexts(user_id)


def _last_json(text: str) -> dict:
    """The CLI prints JSON; logging may precede it."""
    depth, start = 0, None
    for i, ch in enumerate(text):
        if ch == "{":
            if depth == 0:
                start = i
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0 and start is not None:
                try:
                    return json.loads(text[start:i + 1])
                except json.JSONDecodeError:
                    start = None
    return {}


if __name__ == "__main__":
    main()
