"""Operations — Madhav.ai staff only.

    GET    /platform/operations                        is the service all right
    GET    /platform/operations/dependencies            every probe's last state

    GET    /platform/operations/jobs                    work across every tenant
    GET    /platform/operations/jobs/{uid}               one job, shapes only
    GET    /platform/operations/jobs/failing             what is going wrong
    GET    /platform/operations/jobs/dead-letters        what gave up
    POST   /platform/operations/jobs/{uid}/retry         put one back

    GET    /platform/operations/incidents               open and recent
    POST   /platform/operations/incidents               raise one
    GET    /platform/operations/incidents/{uid}          one, with its timeline
    PATCH  /platform/operations/incidents/{uid}          severity, status, owner
    POST   /platform/operations/incidents/{uid}/notes    a line on the timeline
    POST   /platform/operations/incidents/{uid}/resolve  with the closing summary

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
from Backend.operations import cases, incidents, jobs, overview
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
