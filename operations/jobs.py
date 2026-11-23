"""Background work across every tenant, and putting a dead one back.

    jobs.failing()               what is going wrong right now
    jobs.listing(status="failed")  one row per job, shapes only
    jobs.dead_letters()          what gave up, and why
    jobs.retry(actor, job_uid)   put one back on the queue

## What a row may carry

`orch_jobs` holds the customer's work. The column list below is the whole of
what a staff engineer sees, and it was written by going through the table
column by column and asking "could this contain something somebody wrote?"

Excluded, every one of them deliberately:

* `payload` and `result` — the work itself;
* `error_detail` — an exception's own words, which routinely quote the input;
* `case_uid` and `matter_id` — which matter it was about;
* `tenant` — a snapshot of the TenantContext, which carries the matter;
* `version_snapshot` and `dedupe_key` — derived from the input;
* `user_id` — not content, but across tenants a record of who in a firm was
  working on what and when, which is a profile of a customer's staff. Nothing
  operational needs it, so it is not here either.

What is left is the shape of the work: which operation, for which tenant, in
what state, how many attempts, which error *class*, which model, how long it
took, and what it cost. That is enough to answer every operational question and
not enough to read anybody's case.
"""
from __future__ import annotations

import logging
from typing import Any

from Backend.authz import audit as authz_audit
from Backend.authz.principal import Principal
from Backend.db import fetch_all, fetch_one
from Backend.operations import OperationsError

log = logging.getLogger(__name__)

#: The only columns of `orch_jobs` this module ever selects. See the module
#: docstring for what is missing and why. `scratchpad/operations_check.py`
#: fails if a query here names anything else.
SAFE_COLUMNS = """
    j.job_uid::text AS uid, j.operation, j.status, j.queue_class, j.priority_class, j.slo_class,
    j.attempts, j.max_attempts, j.error_code, j.degradation, j.validation_status,
    j.model_name, j.tokens_input, j.tokens_output, j.cost_estimate, j.cost_actual,
    j.llm_latency_ms, j.worker_id, j.created_at, j.queued_at, j.started_at, j.finished_at,
    j.deadline_at, o.name AS organization, o.org_uid::text AS organization_uid
"""

#: Statuses that mean something is wrong, as opposed to in progress.
BAD = ("failed", "dead_letter", "timed_out", "cancelled")


def _statuses(status: str | None) -> list[str] | None:
    if not status:
        return None
    return [part.strip() for part in status.split(",") if part.strip()]


def listing(*, status: str | None = None, operation: str | None = None,
            organization_uid: str | None = None, limit: int = 50,
            before_id: int | None = None) -> dict[str, Any]:
    """Jobs across every tenant, newest first.

    Paged backwards by id rather than by OFFSET: this is read while work is
    being created, and OFFSET would skip and repeat rows.
    """
    limit = max(1, min(int(limit), 200))
    rows = fetch_all(
        f"""
        SELECT j.id, {SAFE_COLUMNS}
          FROM orch_jobs j JOIN organizations o ON o.id = j.organization_id
         WHERE (%s::text[] IS NULL OR j.status = ANY(%s))
           AND (%s::text IS NULL OR j.operation = %s)
           AND (%s::text IS NULL OR o.org_uid::text = %s)
           AND (%s::bigint IS NULL OR j.id < %s)
         ORDER BY j.id DESC
         LIMIT %s
        """,
        [_statuses(status), _statuses(status), operation, operation,
         organization_uid, organization_uid, before_id, before_id, limit + 1])
    more = len(rows) > limit
    rows = rows[:limit]
    return {"results": [{k: v for k, v in row.items() if k != "id"} for row in rows],
            "has_more": more,
            "next_before_id": int(rows[-1]["id"]) if rows and more else None}


def detail(job_uid: str) -> dict[str, Any] | None:
    """One job, and its events — the state changes, never what they carried.

    `orch_job_events.data` is jsonb holding whatever the event was about, which
    on a failure is the exception and on a success can be the result. So this
    selects the event name and the time, and nothing else: an event list is a
    sequence of state changes, and the state changes are the operational fact.
    """
    row = fetch_one(
        f"SELECT j.id, {SAFE_COLUMNS} FROM orch_jobs j "
        f"JOIN organizations o ON o.id = j.organization_id WHERE j.job_uid::text = %s",
        [job_uid])
    if row is None:
        return None
    job_id = row.pop("id")
    events = fetch_all(
        "SELECT event, created_at FROM orch_job_events WHERE job_id = %s ORDER BY id", [job_id])
    return {**row, "events": events, "retryable": row["status"] == "dead_letter"}


def failing(*, window_minutes: int = 60) -> dict[str, Any]:
    """What is going wrong right now, grouped so it can be read at a glance.

    By operation and by tenant, because the two answers lead different ways: one
    operation failing everywhere is a dependency, and every operation failing
    for one tenant is that tenant's configuration.
    """
    window = max(5, min(int(window_minutes), 60 * 24 * 7))
    by_operation = fetch_all(
        """
        SELECT operation, status, count(*) AS n
          FROM orch_jobs
         WHERE finished_at > NOW() - make_interval(mins => %s) AND status = ANY(%s)
         GROUP BY operation, status
         ORDER BY n DESC, operation
         LIMIT 50
        """,
        [window, list(BAD)])
    by_tenant = fetch_all(
        """
        SELECT o.name AS organization, o.org_uid::text AS organization_uid, count(*) AS n
          FROM orch_jobs j JOIN organizations o ON o.id = j.organization_id
         WHERE j.finished_at > NOW() - make_interval(mins => %s) AND j.status = ANY(%s)
         GROUP BY o.name, o.org_uid
         ORDER BY n DESC
         LIMIT 20
        """,
        [window, list(BAD)])
    by_error = fetch_all(
        """
        SELECT COALESCE(error_code, 'none') AS error_code, count(*) AS n
          FROM orch_jobs
         WHERE finished_at > NOW() - make_interval(mins => %s) AND status = ANY(%s)
         GROUP BY error_code ORDER BY n DESC LIMIT 20
        """,
        [window, list(BAD)])
    totals = fetch_one(
        """
        SELECT count(*) FILTER (WHERE status = 'succeeded') AS succeeded,
               count(*) FILTER (WHERE status = ANY(%s)) AS bad,
               count(*) AS finished
          FROM orch_jobs WHERE finished_at > NOW() - make_interval(mins => %s)
        """,
        [list(BAD), window])
    return {
        "window_minutes": window,
        "finished": int((totals or {}).get("finished") or 0),
        "succeeded": int((totals or {}).get("succeeded") or 0),
        "unsuccessful": int((totals or {}).get("bad") or 0),
        # Said as two numbers rather than a rate: a percentage over four jobs
        # reads as a trend, and it is four jobs.
        "by_operation": [dict(r) for r in by_operation],
        "by_organization": [dict(r) for r in by_tenant],
        "by_error_code": [dict(r) for r in by_error],
    }


def queues() -> dict[str, Any]:
    """How much work is waiting, by queue class, across every tenant.

    Counted from `orch_jobs` rather than from the queue table, so a job the
    queue has lost is still visible as waiting — which is the failure this
    number is most useful for.
    """
    rows = fetch_all(
        """
        SELECT queue_class, status, count(*) AS n
          FROM orch_jobs
         WHERE status IN ('queued', 'running', 'committing')
         GROUP BY queue_class, status ORDER BY queue_class, status
        """)
    oldest = fetch_one(
        "SELECT min(queued_at) AS waiting_since FROM orch_jobs WHERE status = 'queued'")
    stuck = fetch_one(
        """
        SELECT count(*) AS n FROM orch_jobs
         WHERE status IN ('running', 'committing') AND locked_until IS NOT NULL
           AND locked_until < NOW()
        """)
    return {
        "by_queue": [dict(r) for r in rows],
        "oldest_waiting_since": (oldest or {}).get("waiting_since"),
        # A lease that has run out while the job still reads as running: either
        # a worker died or one is wedged. `orchestration/recovery.py` reclaims
        # these, so a number that stays up means the reclaim is not running.
        "leases_expired": int((stuck or {}).get("n") or 0),
    }


def dead_letters(*, limit: int = 100) -> list[dict[str, Any]]:
    """Work that gave up, across every tenant.

    `orchestration/recovery.py::dead_letters` answers the same question for one
    organization and includes `error_detail`, which is right there — the
    customer may read their own. This is the platform's view and carries the
    error class only.
    """
    return fetch_all(
        f"""
        SELECT {SAFE_COLUMNS}
          FROM orch_jobs j JOIN organizations o ON o.id = j.organization_id
         WHERE j.status = 'dead_letter'
         ORDER BY j.finished_at DESC NULLS LAST
         LIMIT %s
        """,
        [max(1, min(int(limit), 500))])


def retry(actor: Principal, job_uid: str, *, reason: str, force: bool = False) -> dict[str, Any]:
    """Put a dead-lettered job back on the queue.

    Through `orchestration/recovery.py::replay_dead_letter`, which is the one
    implementation: it holds the row, refuses anything that is not actually
    dead-lettered, refuses a job interrupted mid-commit unless forced — because
    that one may already have written — resets the attempt counter and inserts
    the outbox row the queue reads. None of that is reimplemented here.

    What is added is the tenant. `replay_dead_letter` scopes to
    `tenant.organization_id`, so this builds the context for the job's **own**
    organization: staff act on a tenant's work, never as a member of it, and
    the TenantContext carries no user because no person in that firm asked for
    this.
    """
    # The capability first, before any lookup or any word about this
    # deployment. `perform` below checks it again, which is a dictionary
    # lookup against a cached grant set; without this line a caller with no
    # permission learned whether a uid existed, what an account's status
    # was, or which schema file is unapplied.
    # The deferred imports stay deferred (they pull in the orchestration
    # graph), so the gate goes immediately after them rather than above — the
    # first *statement* that can refuse, and still before any lookup.
    from Backend.governance import sensitive
    from Backend.orchestration import control_plane, recovery
    from Backend.orchestration.contracts import TenantContext

    sensitive.gate(actor, "platform.jobs.retry")

    job = fetch_one(
        "SELECT j.id, j.organization_id, j.status, j.operation, j.error_code, "
        "o.name AS organization, o.org_uid::text AS organization_uid "
        "FROM orch_jobs j JOIN organizations o ON o.id = j.organization_id "
        "WHERE j.job_uid::text = %s", [job_uid])
    if job is None:
        raise OperationsError("not_found", "No such job.", status=404)
    if job["status"] != "dead_letter":
        raise OperationsError(
            "conflict",
            f"That job is {job['status']}. Only one that has given up can be put back.",
            status=409)

    org_id = int(job["organization_id"])
    with sensitive.perform(actor, "platform.jobs.retry", action="jobs.retry",
                           payload={"job_uid": job_uid, "force": "yes" if force else "no"},
                           reason=reason,
                           impact=f"Runs {job['operation']} again for {job['organization']}.",
                           organization_id=org_id, target_type="job",
                           target_id=job_uid) as cur:
        authz_audit.change(cur, actor, "PLATFORM_JOB_RETRIED", organization_id=org_id,
                           resource_type="job", resource_id=job_uid, action="platform.jobs.retry",
                           reason=reason,
                           previous={"status": "dead_letter", "error_code": job["error_code"]},
                           new={"status": "queued", "forced": force})
    # Outside that transaction: `replay_dead_letter` opens its own, holds the
    # job row and writes the outbox entry the queue reads. The audit record
    # above is the staff decision; the replay writes its own job event.
    tenant = TenantContext(organization_id=org_id, user_id=None,
                           plan_type=control_plane.plan_for(org_id), role="platform")
    result = recovery.replay_dead_letter(job_uid, tenant, force=force)
    return {"uid": job_uid, "organization": job["organization"],
            "operation": job["operation"], **(result if isinstance(result, dict) else {})}
