"""Operations — Madhav.ai staff only.

    GET    /platform/operations                        is the service all right
    GET    /platform/operations/dependencies            every probe's last state

    GET    /platform/operations/jobs                    work across every tenant
    GET    /platform/operations/jobs/{uid}               one job, shapes only
    GET    /platform/operations/jobs/failing             what is going wrong
    GET    /platform/operations/jobs/dead-letters        what gave up
    POST   /platform/operations/jobs/{uid}/retry         put one back

    GET    /platform/operations/messaging             every queue and provider
    GET    /platform/operations/messaging/failing      what is going wrong
    GET    /platform/operations/messaging/dead-letters what gave up
    POST   /platform/operations/messaging/{queue}/{uid}/retry  put one back

    GET    /platform/operations/incidents               open and recent
    POST   /platform/operations/incidents               raise one
    GET    /platform/operations/incidents/{uid}          one, with its timeline
    PATCH  /platform/operations/incidents/{uid}          severity, status, owner
    POST   /platform/operations/incidents/{uid}/notes    a line on the timeline
    POST   /platform/operations/incidents/{uid}/resolve  with the closing summary

    GET    /platform/operations/usage                   what the product was used for
    GET    /platform/operations/usage/organizations     each workspace's usage
    GET    /platform/operations/usage/capacity          the quota table
    GET    /platform/operations/ai                      the model layer, and what it did
    GET    /platform/operations/continuity              objectives, backups, restore tests
    PUT    /platform/operations/continuity/objectives   record a measurable promise
    POST   /platform/operations/continuity/backups      a copy was taken
    POST   /platform/operations/continuity/restore-tests  and somebody restored it

    GET    /platform/operations/cases                   support cases
    POST   /platform/operations/cases                   record a request for help
    GET    /platform/operations/cases/{uid}              one, with its notes
    PATCH  /platform/operations/cases/{uid}              status, priority, incident
    POST   /platform/operations/cases/{uid}/notes        a note
    POST   /platform/operations/cases/{uid}/resolve      resolve or close

## What is not here, and where it already lives

The per-tenant job list, workflow views, queue metrics, quotas, the dead-letter
replay for one organization, the dependency probe and the audit-chain
verification are all in `orchestration/router.py` and are scoped to one
organization, which is right for a customer looking at their own work.
`/admin/health/full`, `/db/stats`, `/embeddings/status`, `/healing/stats` and
`/search/status` are in `admin/router.py` on `platform.admin.view`. None of
them is duplicated here.

What this adds is the view **across** tenants, which none of those can give,
and the two things that had no home: an incident and a support case.

## Raising an incident is deliberately cheap

No approval, no step-up, no required reason beyond a title. During an outage the
cost of a needless incident record is nothing and the cost of not raising one is
the whole review. Resolving is the expensive end: it needs a summary of at least
twenty characters, because that sentence is what the review reads and whoever
reads it was not there.
"""
from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, HTTPException, Query
from pydantic import Field

from Backend.authz import guard
from Backend.operations import (ai, cases, continuity, incidents, jobs, messaging,
                                metering, overview)
from Backend.security.models import StrictModel

router = APIRouter(prefix="/platform/operations", tags=["Platform operations"])


def _current():
    return guard.principal()


# ---------------------------------------------------------------------------
# Is the service all right
# ---------------------------------------------------------------------------

@router.get("")
def operations_now(window_minutes: int = Query(60, ge=5, le=10080)):
    """What to look at first.

    `needs_attention` empty means nothing is wrong that this can see — which is
    not the same as everything being fine, and `dependencies_measured` is how a
    reader tells the two apart. There is deliberately no single health score: a
    green light over nine probes, two queues and an incident list hides the
    thing it summarises.
    """
    guard.require_capability("platform.incidents.read")
    return overview.now(window_minutes=window_minutes)


@router.get("/dependencies")
def dependency_states():
    """Every dependency's last measured state, and whether it was measured at all.

    Nothing is probed here — `POST /orchestration/health/probe` is what
    measures. Probing nine dependencies on every page view would make a status
    page the heaviest thing in the system.
    """
    guard.require_capability("platform.admin.view")
    return {"results": overview.dependencies()}


# ---------------------------------------------------------------------------
# Jobs, across every tenant
# ---------------------------------------------------------------------------

@router.get("/jobs/failing")
def failing_jobs(window_minutes: int = Query(60, ge=5, le=10080)):
    """What is going wrong, grouped by operation and by tenant.

    The two groupings lead different ways: one operation failing everywhere is a
    dependency, and every operation failing for one tenant is that tenant's own
    configuration.
    """
    guard.require_capability("platform.jobs.read")
    return jobs.failing(window_minutes=window_minutes)


@router.get("/jobs/dead-letters")
def dead_letter_jobs(limit: int = Query(100, ge=1, le=500)):
    guard.require_capability("platform.jobs.read")
    return {"results": jobs.dead_letters(limit=limit)}


@router.get("/jobs")
def list_jobs(status: str | None = Query(default=None, max_length=200),
              operation: str | None = Query(default=None, max_length=120),
              organization: str | None = Query(default=None, max_length=64),
              limit: int = Query(50, ge=1, le=200),
              before_id: int | None = Query(default=None, ge=1)):
    """Jobs across every tenant.

    Shapes only: the operation, the status, the error *class*, the timings, the
    model and the cost. Never the payload, the result, the error text, the
    matter — or the person, which across tenants is a profile of a customer's
    staff rather than an operational fact.
    """
    guard.require_capability("platform.jobs.read")
    return jobs.listing(status=status, operation=operation, organization_uid=organization,
                        limit=limit, before_id=before_id)


@router.get("/jobs/{job_uid}")
def job_detail(job_uid: str):
    guard.require_capability("platform.jobs.read")
    found = jobs.detail(job_uid)
    if found is None:
        raise HTTPException(status_code=404, detail={"code": "not_found",
                                                     "message": "No such job."})
    return found


class DeliveryRetry(StrictModel):
    """Only a reason. There is no `force`: unlike a job, a delivery that gave
    up has written nothing, so there is no half-committed state to override."""

    reason: str = Field(min_length=10, max_length=1000)


class JobRetry(StrictModel):
    reason: str = Field(min_length=10, max_length=1000)
    #: A job interrupted while saving may already have written, so it is refused
    #: unless somebody says they have checked. That guard lives in
    #: `orchestration/recovery.py` and is not reimplemented here.
    force: bool = False


@router.post("/jobs/{job_uid}/retry")
def retry_job(job_uid: str, payload: JobRetry):
    """Put a dead-lettered job back on the queue, for its own tenant."""
    return jobs.retry(_current(), job_uid, reason=payload.reason, force=payload.force)


# ---------------------------------------------------------------------------
# Messaging: the three queues that carry everything this product sends
# ---------------------------------------------------------------------------

@router.get("/messaging")
def messaging_health():
    """Queue depth, queue **age**, provider state and what needs attention.

    Age is the alarm and depth is the context: the failure this is designed
    against is a relay that stopped entirely, and a deep queue looks identical
    to a busy hour. `operations/messaging.py` explains the choice.
    """
    guard.require_capability("platform.incidents.read")
    return messaging.health()


@router.get("/messaging/failing")
def failing_deliveries(window_minutes: int = Query(60, ge=5, le=10080)):
    """Delivery failures by error class and by tenant, over a window."""
    guard.require_capability("platform.jobs.read")
    return messaging.failing(window_minutes=window_minutes)


@router.get("/messaging/dead-letters")
def dead_letter_deliveries(limit: int = Query(100, ge=1, le=500)):
    """What gave up, across all three queues. Error class only, never content."""
    guard.require_capability("platform.jobs.read")
    return {"results": messaging.dead_letters(limit=limit)}


@router.post("/messaging/{queue}/{uid}/retry")
def retry_delivery(queue: str, uid: str, payload: DeliveryRetry):
    """Put one delivery that gave up back on its queue.

    One at a time, with a reason. A webhook delivery in `refused` cannot be
    retried here at all: the guard rejected the address, so the fix is the
    endpoint, not the row.
    """
    return messaging.retry(_current(), queue, uid, reason=payload.reason)


# ---------------------------------------------------------------------------
# Incidents
# ---------------------------------------------------------------------------

@router.get("/incidents")
def list_incidents(open_only: bool = Query(default=False),
                   severity: str | None = Query(default=None, max_length=8),
                   limit: int = Query(50, ge=1, le=200)):
    guard.require_capability("platform.incidents.read")
    return {"results": incidents.listing(open_only=open_only, severity=severity, limit=limit),
            "configured": incidents.available(),
            "severities": incidents.SEVERITY_MEANING}


class IncidentOpen(StrictModel):
    title: str = Field(min_length=8, max_length=200)
    severity: Literal["sev1", "sev2", "sev3", "sev4"] = "sev3"
    summary: str | None = Field(default=None, max_length=4000)
    #: Dependency, operation or surface names — never a matter, a document or a
    #: client. `operations/` cannot read a tenant table, so there is nothing
    #: here for it to copy one from.
    affected: list[str] = Field(default_factory=list, max_length=20)
    customer_impact: bool = False
    #: When it really began, if that is known. Separate from when it was
    #: noticed, because the gap between them is the thing worth improving.
    started_at: str | None = Field(default=None, max_length=40)
    take_ownership: bool = True


@router.post("/incidents", status_code=201)
def open_incident(payload: IncidentOpen):
    return incidents.open(_current(), title=payload.title, severity=payload.severity,
                          summary=payload.summary, affected=payload.affected,
                          customer_impact=payload.customer_impact,
                          started_at=payload.started_at, take_ownership=payload.take_ownership)


@router.get("/incidents/{uid}")
def incident_detail(uid: str):
    guard.require_capability("platform.incidents.read")
    found = incidents.detail(uid)
    if found is None:
        raise HTTPException(status_code=404, detail={"code": "not_found",
                                                     "message": "No such incident."})
    return found


class IncidentUpdate(StrictModel):
    severity: Literal["sev1", "sev2", "sev3", "sev4"] | None = None
    # Not `resolved`: that needs a summary, so it is its own route.
    status: Literal["investigating", "identified", "monitoring"] | None = None
    summary: str | None = Field(default=None, max_length=4000)
    affected: list[str] | None = Field(default=None, max_length=20)
    customer_impact: bool | None = None
    owner: str | None = Field(default=None, max_length=64)
    reason: str = Field(default="", max_length=1000)


@router.patch("/incidents/{uid}")
def update_incident(uid: str, payload: IncidentUpdate):
    return incidents.update(_current(), uid, severity=payload.severity, status=payload.status,
                            summary=payload.summary, affected=payload.affected,
                            customer_impact=payload.customer_impact, owner=payload.owner,
                            reason=payload.reason)


class TimelineNote(StrictModel):
    text: str = Field(min_length=3, max_length=2000)


@router.post("/incidents/{uid}/notes", status_code=201)
def add_incident_note(uid: str, payload: TimelineNote):
    """A line on the timeline. The thing done most often during an incident, so
    it is the cheapest thing to do."""
    return incidents.note(_current(), uid, text=payload.text)


class IncidentResolution(StrictModel):
    summary: str = Field(min_length=20, max_length=4000)
    reason: str = Field(default="", max_length=1000)


@router.post("/incidents/{uid}/resolve")
def resolve_incident(uid: str, payload: IncidentResolution):
    return incidents.resolve(_current(), uid, summary=payload.summary, reason=payload.reason)


# ---------------------------------------------------------------------------
# Support cases
# ---------------------------------------------------------------------------

@router.get("/cases")
def list_cases(open_only: bool = Query(default=False),
               priority: str | None = Query(default=None, max_length=10),
               organization: str | None = Query(default=None, max_length=64),
               incident: str | None = Query(default=None, max_length=64),
               limit: int = Query(50, ge=1, le=200)):
    guard.require_capability("platform.cases.read")
    return {"results": cases.listing(open_only=open_only, priority=priority,
                                     organization_uid=organization, incident=incident,
                                     limit=limit),
            "configured": cases.available()}


class CaseOpen(StrictModel):
    #: Staff-authored operational text. Nothing in this repository copies a
    #: matter title, a document name or a client into it — `operations/` cannot
    #: read a tenant table at all.
    subject: str = Field(min_length=8, max_length=300)
    organization_uid: str | None = Field(default=None, max_length=64)
    reporter_email: str | None = Field(default=None, max_length=254)
    priority: Literal["low", "normal", "high", "urgent"] = "normal"
    note: str | None = Field(default=None, max_length=4000)
    take_ownership: bool = True


@router.post("/cases", status_code=201)
def open_case(payload: CaseOpen):
    """Record that somebody asked for help.

    A case is **not** a way into a workspace. If helping needs looking at the
    customer's own records, that is a support grant — scoped, expiring, approved
    by a second person, logged, and the customer told. Link it with
    `support_grant_uid` so the case records that such access was needed.
    """
    return cases.open(_current(), subject=payload.subject,
                      organization_uid=payload.organization_uid,
                      reporter_email=payload.reporter_email, priority=payload.priority,
                      note_text=payload.note, take_ownership=payload.take_ownership)


@router.get("/cases/{uid}")
def case_detail(uid: str):
    guard.require_capability("platform.cases.read")
    found = cases.detail(uid)
    if found is None:
        raise HTTPException(status_code=404, detail={"code": "not_found",
                                                     "message": "No such case."})
    return found


class CaseUpdate(StrictModel):
    status: Literal["open", "waiting_on_customer", "waiting_on_us"] | None = None
    priority: Literal["low", "normal", "high", "urgent"] | None = None
    owner: str | None = Field(default=None, max_length=64)
    #: The incident this case turned out to be about, so "fourteen people
    #: reported this" is a query rather than a memory.
    incident: str | None = Field(default=None, max_length=64)
    #: The support grant that was needed to look into it. Recorded as its own
    #: line in the case, because that somebody went into the workspace is a
    #: fact a later reader should not have to infer.
    support_grant_uid: str | None = Field(default=None, max_length=64)


@router.patch("/cases/{uid}")
def update_case(uid: str, payload: CaseUpdate):
    return cases.update(_current(), uid, status=payload.status, priority=payload.priority,
                        owner=payload.owner, incident=payload.incident,
                        support_grant_uid=payload.support_grant_uid)


class CaseNote(StrictModel):
    text: str = Field(min_length=3, max_length=4000)


@router.post("/cases/{uid}/notes", status_code=201)
def add_case_note(uid: str, payload: CaseNote):
    return cases.note(_current(), uid, text=payload.text)


class CaseResolution(StrictModel):
    summary: str = Field(min_length=10, max_length=4000)
    #: `close` is for a case that needs no answer — a duplicate, or somebody
    #: who stopped replying — so the two are told apart in the record rather
    #: than both reading as solved.
    close: bool = False


@router.post("/cases/{uid}/resolve")
def resolve_case(uid: str, payload: CaseResolution):
    return cases.resolve(_current(), uid, summary=payload.summary, close=payload.close)


# ---------------------------------------------------------------------------
# Usage
# ---------------------------------------------------------------------------

@router.get("/usage")
def usage_totals(days: int = Query(30, ge=1, le=365)):
    """What the product was used for, across every tenant.

    There is no usage table: the event stream is `orch_jobs`, which already
    carries the organization, operation, model, tokens, cost and timings of
    every expensive thing — and keeps them through the retention sweep, which
    empties a job's payload and result and leaves the row "for counting". A
    second one would be a second source of truth for how much a customer used.
    """
    guard.require_capability("platform.usage.read")
    return metering.totals(days=days)


@router.get("/usage/organizations")
def usage_by_organization(days: int = Query(30, ge=1, le=365),
                          limit: int = Query(50, ge=1, le=200)):
    guard.require_capability("platform.usage.read")
    return {"results": metering.by_organization(days=days, limit=limit)}


@router.get("/usage/capacity")
def usage_capacity():
    """Operational capacity the platform tunes, which is not what a plan was
    sold with. Both are shown, because confusing them is how a capacity problem
    gets explained to a customer as a billing one."""
    guard.require_capability("platform.usage.read")
    return metering.capacity()


@router.get("/usage/organizations/{org_uid}")
def usage_for_organization(org_uid: str, days: int = Query(30, ge=1, le=365)):
    """One workspace's usage, and what its plan allows.

    Each limit says how it is counted, in the enforcing code's own words. If
    this page counted AI runs over a rolling day while the enforcement counts
    them since midnight UTC, it would show a figure that disagreed with the
    refusal the customer had just received.
    """
    guard.require_capability("platform.usage.read")
    found = metering.organization(org_uid, days=days)
    if found is None:
        raise HTTPException(status_code=404, detail={"code": "not_found",
                                                     "message": "No such organization."})
    return found


# ---------------------------------------------------------------------------
# The model layer
# ---------------------------------------------------------------------------

@router.get("/ai")
def ai_state(days: int = Query(7, ge=1, le=90)):
    """How the model layer is configured, and what it actually did.

    `configuration.editable` is **false**, and the response says why: the model
    layer reads deployment settings, so a control here that appeared to switch
    models would not. `platform.ai.change` has no route for that reason, and
    `authz/PERMISSIONS.md` reports it as having none.
    """
    guard.require_capability("platform.ai.read")
    return {"configuration": ai.configuration(), "routing": ai.routing(),
            "behaviour": ai.behaviour(days=days)}


# ---------------------------------------------------------------------------
# Continuity
# ---------------------------------------------------------------------------

@router.get("/continuity")
def continuity_summary():
    """What we promise, whether we met it, and what we have a copy of.

    Nothing in this deployment takes a backup. With an empty register,
    `backups.recorded` is false and every figure under it is null with a
    sentence saying why — never zero, and never the target.
    """
    guard.require_capability("platform.backups.read")
    return continuity.summary()


class Objective(StrictModel):
    name: str = Field(min_length=8, max_length=200)
    #: Only what this system can measure from the job records it keeps. The
    #: database carries the same list as a CHECK, so an unmeasurable promise is
    #: refused even from psql.
    metric: Literal["job_success_rate", "job_latency_p95_seconds", "queue_wait_p95_seconds"]
    target: float = Field(ge=0)
    comparison: Literal["at_least", "at_most"]
    operation: str | None = Field(default=None, max_length=120)
    window_days: int = Field(default=30, ge=1, le=90)
    #: Below this many samples the objective reports "not enough data" rather
    #: than a figure. A hundred per cent over three jobs is not a measurement.
    minimum_samples: int = Field(default=20, ge=1, le=100000)
    notes: str | None = Field(default=None, max_length=2000)
    enabled: bool = True


@router.put("/continuity/objectives")
def set_objective(payload: Objective):
    """Record a promise about the service — only one that can be checked."""
    return continuity.set_objective(
        _current(), name=payload.name, metric=payload.metric, target=payload.target,
        comparison=payload.comparison, operation=payload.operation,
        window_days=payload.window_days, minimum_samples=payload.minimum_samples,
        notes=payload.notes, enabled=payload.enabled)


class BackupRecord(StrictModel):
    target: Literal["database", "storage", "other"]
    status: Literal["succeeded", "failed", "partial"]
    started_at: str = Field(min_length=10, max_length=40)
    finished_at: str | None = Field(default=None, max_length=40)
    size_bytes: int | None = Field(default=None, ge=0)
    #: Where it is, in words. Deliberately not a path or a credential: this
    #: register says a copy exists and roughly where to ask for it, and nothing
    #: in it should ever be enough to fetch one.
    location_note: str | None = Field(default=None, max_length=500)
    notes: str | None = Field(default=None, max_length=2000)
    #: Whether a person typed this in or infrastructure reported it. Kept
    #: because the two are worth different amounts.
    source: Literal["manual", "api"] = "manual"


@router.post("/continuity/backups", status_code=201)
def record_backup(payload: BackupRecord):
    """Record that a copy was taken. This takes no copy."""
    return continuity.record_backup(
        _current(), target=payload.target, status=payload.status, started_at=payload.started_at,
        finished_at=payload.finished_at, size_bytes=payload.size_bytes,
        location_note=payload.location_note, notes=payload.notes, source=payload.source)


class RestoreTest(StrictModel):
    performed_at: str = Field(min_length=10, max_length=40)
    outcome: Literal["succeeded", "failed", "partial"]
    backup_uid: str | None = Field(default=None, max_length=64)
    duration_minutes: int | None = Field(default=None, ge=0, le=100000)
    #: What was lost, in words. Not a number: "the last eleven minutes of
    #: writes" is a finding, and a column of minutes invites an average.
    data_loss_note: str | None = Field(default=None, max_length=500)
    restored_to: str | None = Field(default=None, max_length=200)
    notes: str | None = Field(default=None, max_length=2000)
    password: str | None = Field(default=None, max_length=512)
    totp: str | None = Field(default=None, max_length=12)


@router.post("/continuity/restore-tests", status_code=201)
def record_restore(payload: RestoreTest):
    """Record that somebody restored a copy, and what happened.

    `platform.backups.verify`, which needs step-up and a second person: this is
    the record a recovery claim rests on, and an unverified claim about recovery
    is the most expensive kind of wrong.
    """
    return continuity.record_restore(
        _current(), performed_at=payload.performed_at, outcome=payload.outcome,
        backup_uid=payload.backup_uid, duration_minutes=payload.duration_minutes,
        data_loss_note=payload.data_loss_note, restored_to=payload.restored_to,
        notes=payload.notes, password=payload.password, totp=payload.totp)
