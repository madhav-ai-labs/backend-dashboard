"""Background work re-checks authorization — at admission, at start and at the
commit point — and never changes the context it was admitted in.

    python Backend/scratchpad/authz_worker_check.py

Drives real drafting jobs (a scripted model, no Ollama) as fixture users:
revoked before start, revoked mid-generation, suspended, walled; admission
refusals; the tenant matter resolved from the database; the job's view for
its owner, an operator and anyone else; platform principals. Attached jobs
only — nothing is left for another process's workers to pick up.
Self-cleaning.
"""
from __future__ import annotations

import os

os.environ.setdefault("ORCHESTRATION_WORKERS_ENABLED", "false")

from contextlib import contextmanager  # noqa: E402

from authz_fixture import Fixture, Suite  # noqa: E402

from Backend.auth import context as auth_context  # noqa: E402
from Backend.authz import engine, resources as res  # noqa: E402
from Backend.authz.guard import AccessDenied  # noqa: E402
from Backend.authz.principal import acting_as, bump_versions  # noqa: E402
from Backend.db import db_cursor, fetch_one  # noqa: E402
from Backend.drafting import drafting_router  # noqa: E402
from Backend.orchestration import control_plane, request_manager as rm, runtime, store  # noqa: E402
from Backend.orchestration.contracts import OrchestrationError  # noqa: E402
from Backend.orchestration.operations import documents as doc_ops  # noqa: E402

s = Suite("authorization in background work")
fx = Fixture()


@contextmanager
def signed_in(user, org):
    """What the auth middleware establishes for a request: identity + principal."""
    token = auth_context.set_context({"organization_id": org.id, "organization_uid": org.uid, "user_id": user.id,
                                      "user_uid": user.uid, "user_email": user.email})
    try:
        with acting_as(fx.principal(user, org)):
            yield control_plane.tenant_from_request()
    finally:
        auth_context.reset_context(token)


def submit(user, org, operation, payload):
    with signed_in(user, org) as tenant:
        return rm.submit(operation, payload, tenant, start=False)


def refused(fn, *a, **kw):
    try:
        fn(*a, **kw)
    except (AccessDenied, OrchestrationError) as exc:
        return exc
    return None


def job(job_id):
    return store.get_job(job_id) or {}


def content(artifact):
    return fetch_one("SELECT content FROM workspace_artifacts WHERE id = %s", [artifact.id])["content"]


def end_assignment(org, matter, user):
    with db_cursor(commit=True) as cur:
        cur.execute("UPDATE matter_assignments SET status = 'completed' WHERE matter_id = %s AND subject_type = 'user' "
                    "AND subject_id = %s AND status = 'active'", [matter.id, user.id])
        bump_versions(cur, f"org:{org.id}")


real_stream = drafting_router.stream_llm_completion
try:
    alice = fx.user("Alice")
    bob = fx.user("Bob")
    carol = fx.user("Carol")
    erin = fx.user("Erin")
    firm_a = fx.firm("Firm A", owner=alice)
    firm_b = fx.firm("Firm B", owner=erin)
    fx.member(firm_a, bob, "junior_lawyer")
    fx.member(firm_a, carol, "intern")
    m1 = fx.matter(firm_a, alice, "Worker matter")
    m2 = fx.matter(firm_a, alice, "Unassigned")
    mb = fx.matter(firm_b, erin, "Firm B")
    fx.assign(firm_a, m1, bob, "drafter")
    ORIGINAL = "<h2>GROUNDS</h2><p>The applicant has no antecedents.</p>"

    def draft(matter=m1):
        a = fx.artifact(firm_a, alice, matter=matter, content=ORIGINAL)
        return a

    def model(text="<h2>GROUNDS</h2><p>A refined ground.</p>", during=None):
        def stream(prompt, **kw):
            if during:
                during()
            yield text
        drafting_router.stream_llm_completion = stream

    # ------------------------------------------------------------ admission
    s.section("admission")
    a = draft(m2)
    s.check("a refinement of a draft the caller cannot reach is refused before any job exists",
            isinstance(refused(submit, bob, firm_a, "drafting.refine",
                               {"artifact_uid": a.uid, "instruction": "shorten"}), (AccessDenied, OrchestrationError)))
    s.check("…and no job was created", not fetch_one(
        "SELECT 1 AS x FROM orch_jobs WHERE organization_id = %s AND user_id = %s", [firm_a.id, bob.id]))
    s.check("a draft cannot be generated into another firm's matter",
            isinstance(refused(submit, bob, firm_a, "drafting.generate",
                               {"title": "x", "instructions": "x", "draft_type": "research_memo",
                                "matter_uid": mb.uid}), AccessDenied))
    s.check("an intern cannot run an export job (no export)",
            isinstance(refused(submit, carol, firm_a, "drafting.export_pdf", {"draft": "<p>x</p>"}), AccessDenied))
    b_ok = draft()
    h = submit(bob, firm_a, "drafting.refine", {"artifact_uid": b_ok.uid, "instruction": "shorten",
                                                "matter_uid": m1.uid})
    s.check("an allowed refinement is admitted, recording the verified matter",
            h.job["matter_id"] == m1.id and h.job["organization_id"] == firm_a.id and h.job["user_id"] == bob.id)
    h2 = submit(bob, firm_a, "drafting.refine", {"artifact_uid": b_ok.uid, "instruction": "shorten again",
                                                 "matter_uid": mb.uid})
    s.check("a client-supplied matter from another firm is never recorded on the job", h2.job["matter_id"] is None)
    rm.cancel(h2.job_uid, control_plane.TenantContext(organization_id=firm_a.id, user_id=bob.id,
                                                      plan_type="default", role=None))

    # ------------------------------------------------------------ start
    s.section("re-authorized when the job starts")
    model()
    end_assignment(firm_a, m1, bob)
    ended = runtime.execute_job(h.job["id"], "authz-worker")
    row = job(h.job["id"])
    s.check("access removed while it waited: the job fails, never retried",
            ended == "failed" and row["error_code"] == "not_found", (ended, row.get("error_code")))
    s.check("…the draft is untouched", content(b_ok) == ORIGINAL)
    s.check("…and the failure names no reason", "MATTER_ACCESS" not in (row.get("error_detail") or ""))
    fx.assign(firm_a, m1, bob, "drafter")

    h = submit(bob, firm_a, "drafting.refine", {"artifact_uid": b_ok.uid, "instruction": "x"})
    fx.set_member(firm_a, bob, status="suspended")   # admitted while active, suspended before it ran
    ended = runtime.execute_job(h.job["id"], "authz-worker")
    row = job(h.job["id"])
    s.check("a job whose user was suspended stops at start (the context is re-validated)",
            ended == "failed" and row["error_code"] == "permission_denied", (ended, row.get("error_code")))
    fx.set_member(firm_a, bob, status="active")

    # ------------------------------------------------------------ commit
    s.section("re-authorized at the commit point")
    c1 = draft()
    h = submit(bob, firm_a, "drafting.refine", {"artifact_uid": c1.uid, "instruction": "shorten"})
    model(during=lambda: end_assignment(firm_a, m1, bob))
    ended = runtime.execute_job(h.job["id"], "authz-worker")
    row = job(h.job["id"])
    s.check("access revoked mid-generation: nothing is written",
            ended == "failed" and content(c1) == ORIGINAL, (ended, row.get("error_code")))
    fx.assign(firm_a, m1, bob, "drafter")
    c2 = draft()
    h = submit(bob, firm_a, "drafting.refine", {"artifact_uid": c2.uid, "instruction": "shorten"})
    model(during=lambda: fx.wall(firm_a, matter=m1, members=[bob]))
    ended = runtime.execute_job(h.job["id"], "authz-worker")
    s.check("a wall raised mid-generation: nothing is written", ended == "failed" and content(c2) == ORIGINAL, ended)

    fresh_user = fx.user("Dana")
    fx.member(firm_a, fresh_user, "junior_lawyer")
    m3 = fx.matter(firm_a, alice, "Clean matter")
    fx.assign(firm_a, m3, fresh_user, "drafter")
    c3 = draft(m3)
    h = submit(fresh_user, firm_a, "drafting.refine", {"artifact_uid": c3.uid, "instruction": "shorten"})
    model()
    ended = runtime.execute_job(h.job["id"], "authz-worker")
    s.check("with access intact, the same job commits", ended == "succeeded" and "refined" in content(c3),
            (ended, job(h.job["id"]).get("error_detail")))
    row = job(h.job["id"])
    s.check("the job kept the context it was admitted in",
            row["organization_id"] == firm_a.id and row["user_id"] == fresh_user.id)

    # ------------------------------------------------------------ visibility
    s.section("who sees the job")
    tenant = lambda u, o: control_plane.TenantContext(organization_id=o.id, user_id=u.id,  # noqa: E731
                                                       plan_type="default", role=None)
    s.check("its owner sees it in full", rm.job_for(h.job_uid, tenant(fresh_user, firm_a))["_visibility"] == "full")
    s.check("an operator (ops.view) sees it only redacted",
            rm.job_for(h.job_uid, tenant(alice, firm_a), allow_redacted=True)["_visibility"] == "redacted")
    s.check("…and cannot open it as a full view", isinstance(refused(rm.job_for, h.job_uid, tenant(alice, firm_a)),
                                                             OrchestrationError))
    s.check("a colleague without ops.view cannot see it at all",
            isinstance(refused(rm.job_for, h.job_uid, tenant(carol, firm_a), allow_redacted=True), OrchestrationError))
    s.check("another firm cannot see it", isinstance(refused(rm.job_for, h.job_uid, tenant(erin, firm_b),
                                                             allow_redacted=True), OrchestrationError))
    from Backend.orchestration.router import _public_job

    red = _public_job(store.get_job(h.job["id"]), redacted=True)
    s.check("the redacted view carries no result, case, error text or payload",
            red["redacted"] and not ({"result", "case_uid", "model", "tokens", "payload"} & set(red)))

    # ------------------------------------------------------------ hooks and platform
    s.section("operation hooks and platform principals")
    d_ok = fx.document(firm_a, alice, matter=m1)
    t_bob = tenant(bob, firm_a)
    s.check("document steps refuse a document the user cannot read",
            isinstance(refused(doc_ops._authorize, tenant(carol, firm_a), {"document_uid": d_ok.uid}), AccessDenied))
    execute_deleted = fx.document(firm_a, alice, matter=m1)
    with db_cursor(commit=True) as cur:
        cur.execute("UPDATE workspace_documents SET is_deleted = TRUE WHERE id = %s", [execute_deleted.id])
    err = refused(doc_ops._authorize, t_bob, {"document_uid": execute_deleted.uid})
    s.check("a document deleted while waiting is a stale cancel, as before",
            isinstance(err, OrchestrationError) and err.code == "stale_input", err)
    system = control_plane.system_tenant()
    p_sys = control_plane.principal_for(system)
    s.check("platform work runs as a service principal", p_sys.kind == "service")
    s.check("…which reaches no tenant draft", not engine.authorize(p_sys, "artifact.view", c3).allowed)
    s.check("…and the platform context is nobody's workspace",
            fetch_one("SELECT count(*) AS n FROM organization_members m JOIN organizations o ON o.id = m.organization_id "
                      "WHERE o.org_type = 'platform'")["n"] == 0)
    ghost = control_plane.TenantContext(organization_id=firm_b.id, user_id=bob.id, plan_type="default", role=None)
    s.check("a tenant naming a firm the user does not belong to acts as nobody",
            control_plane.principal_for(ghost).kind == "anonymous")
    s.check("…so its hooks refuse", isinstance(refused(doc_ops._authorize, ghost, {"document_uid": d_ok.uid}),
                                               AccessDenied))
except Exception as exc:  # noqa: BLE001
    import traceback

    traceback.print_exc()
    s.check("suite ran to completion", False, f"{type(exc).__name__}: {exc}")
finally:
    drafting_router.stream_llm_completion = real_stream

s.finish(fx)
