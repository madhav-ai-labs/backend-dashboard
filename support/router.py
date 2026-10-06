"""Support access endpoints — Madhav.ai staff only.

    POST   /platform/support/grants                     request access
    GET    /platform/support/grants                     what has been asked and granted
    GET    /platform/support/grants/{uid}                one grant and everything done under it
    POST   /platform/support/grants/{uid}/approve        a SECOND admin approves
    POST   /platform/support/grants/{uid}/reject
    POST   /platform/support/grants/{uid}/revoke
    POST   /platform/support/grants/{uid}/review         clear an emergency's review

    GET /platform/support/orgs/{org_uid}/diagnostics     the states, not the data
    GET /platform/support/orgs/{org_uid}/members
    GET /platform/support/orgs/{org_uid}/audit
    GET /platform/support/orgs/{org_uid}/access/{user_uid}

Note the shape of the read routes: the organization is **named in the path**.
There is no "switch into the customer" anywhere, so staff can never be working
inside a customer's workspace without having said which one and why.

Every read builds its principal from a live grant, records the access, and
returns state — never matter content, never a document, never a draft.
"""
from __future__ import annotations

from fastapi import APIRouter, Query
from pydantic import BaseModel, Field

from Backend.authz import admin, guard
from Backend.support import service
from Backend.support.service import SupportError
from Backend.security.models import StrictModel

router = APIRouter(prefix="/platform/support", tags=["Platform support"])


class GrantRequest(StrictModel):
    organization_uid: str = Field(min_length=8, max_length=64)
    kind: str = Field(default="support", pattern="^(support|break_glass|emergency)$")
    reason: str = Field(min_length=20, max_length=2000)
    minutes: int | None = Field(default=None, ge=1, le=480)
    matter_uid: str | None = Field(default=None, max_length=64)
    incident_ref: str | None = Field(default=None, max_length=120)
    write: bool = False
    export: bool = False
    # Step-up re-authentication: the session alone is not enough.
    password: str | None = Field(default=None, max_length=200)
    totp: str | None = Field(default=None, max_length=12)


class ApproveRequest(StrictModel):
    capabilities: list[str] | None = None
    write: bool = False
    export: bool = False
    minutes: int | None = Field(default=None, ge=1, le=480)
    password: str | None = Field(default=None, max_length=200)
    totp: str | None = Field(default=None, max_length=12)


class ReasonRequest(StrictModel):
    reason: str | None = Field(default=None, max_length=500)


class ReviewRequest(StrictModel):
    note: str = Field(min_length=20, max_length=2000)


@router.post("/grants", status_code=201)
def request_grant(payload: GrantRequest):
    return service.request(guard.principal(), organization_uid=payload.organization_uid, kind=payload.kind,
                           reason=payload.reason, minutes=payload.minutes, matter_uid=payload.matter_uid,
                           incident_ref=payload.incident_ref, write=payload.write, export=payload.export,
                           password=payload.password, totp=payload.totp)


@router.get("/grants")
def list_grants(status: str | None = Query(default=None, max_length=24),
                organization_uid: str | None = Query(default=None, max_length=64),
                limit: int = Query(50, ge=1, le=200)):
    return {"results": service.list_grants(guard.principal(), status=status,
                                           organization_uid=organization_uid, limit=limit)}


@router.get("/grants/{uid}")
def grant_detail(uid: str):
    return service.grant_detail(guard.principal(), uid)


@router.post("/grants/{uid}/approve")
def approve(uid: str, payload: ApproveRequest):
    return service.approve(guard.principal(), uid, capabilities=payload.capabilities, write=payload.write,
                           export=payload.export, minutes=payload.minutes, password=payload.password,
                           totp=payload.totp)


@router.post("/grants/{uid}/reject")
def reject(uid: str, payload: ReasonRequest):
    return service.reject(guard.principal(), uid, reason=payload.reason)


@router.post("/grants/{uid}/revoke")
def revoke(uid: str, payload: ReasonRequest):
    return service.revoke(guard.principal(), uid, reason=payload.reason)


@router.post("/grants/{uid}/review")
def review(uid: str, payload: ReviewRequest):
    return service.review(guard.principal(), uid, note=payload.note)


# ---------------------------------------------------------------------------
# Working under a grant
# ---------------------------------------------------------------------------

def _under_grant(org_uid: str, *, event: str, action: str):
    """The support principal for this request, with the access recorded.

    Two different refusals on purpose. Someone who is not Madhav.ai staff is
    told plainly that this is not theirs (403) — the route is in the public
    schema, so that reveals nothing. Staff *without an approved grant* get a
    404 instead, so an unapproved request cannot be used to find out which
    organizations exist.
    """
    guard.require_capability("platform.support.request")
    principal, grant = service.principal_for(guard.principal(), org_uid)
    service.record(grant, event=event, action=action, actor=guard.principal())
    return principal, grant


@router.get("/orgs/{org_uid}/diagnostics")
def diagnostics(org_uid: str):
    """The seven states and the counts — never a matter title or a client name."""
    principal, grant = _under_grant(org_uid, event="SUPPORT_VIEWED_DIAGNOSTICS", action="org.diagnostics")
    return service.diagnostics(principal, grant)


@router.get("/orgs/{org_uid}/members")
def members(org_uid: str):
    """The member directory: who is here, their role and seat. No content."""
    principal, _ = _under_grant(org_uid, event="SUPPORT_VIEWED_MEMBERS", action="member.view")
    return {"results": admin.list_members(principal)}


@router.get("/orgs/{org_uid}/audit")
def audit(org_uid: str, limit: int = Query(100, ge=1, le=500),
          before_id: int | None = Query(default=None, ge=1)):
    """The customer's own audit trail — which is also where this very access is
    recorded, so the record of support looking is visible to the customer."""
    principal, _ = _under_grant(org_uid, event="SUPPORT_VIEWED_AUDIT", action="audit.view")
    return admin.list_audit(principal, limit=limit, before_id=before_id)


@router.get("/orgs/{org_uid}/access/{user_uid}")
def access_review(org_uid: str, user_uid: str):
    """Why one member can or cannot work: the composed picture, no matter names."""
    principal, _ = _under_grant(org_uid, event="SUPPORT_VIEWED_ACCESS", action="access.review")
    return admin.diagnose(principal, user_uid)


def support_error_handler(_request, exc: SupportError):
    from fastapi.responses import JSONResponse

    return JSONResponse(status_code=exc.status, content={"detail": {"code": exc.code, "message": exc.message}})
