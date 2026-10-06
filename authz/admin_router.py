"""Organization administration routes.

    /org/members, /org/invitations, /org/roles, /org/profiles, /org/teams,
    /org/grants, /org/walls, /org/policy, /org/audit, /org/access-review,
    /org/matters (the identifier-only register), /org/explain
    /invitations/{token}                 preview / accept / decline
    /matters/{uid}/participants          who works on a matter
    /organizations (POST)                create an organization and move into it

Thin: each route calls one `authz.admin` function with the current principal.
"""
from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Query, Response
from pydantic import BaseModel, Field

from Backend.auth.context import get_current_context
from Backend.authz import admin, contexts
from Backend.authz.guard import principal as current
from Backend.authz.router import switch_to
from Backend.security.models import StrictModel

router = APIRouter(tags=["Organization administration"])


def _fail(exc: admin.AdminError | contexts.ContextError):
    if isinstance(exc, contexts.ContextError):
        raise HTTPException(status_code=422, detail={"code": "invalid", "message": str(exc)})
    status = {"invalid": 422, "conflict": 409, "not_found": 404}.get(exc.code, 400)
    raise HTTPException(status_code=status, detail={"code": exc.code, "message": exc.message})


def _run(fn, *args, **kwargs) -> Any:
    try:
        return fn(*args, **kwargs)
    except (admin.AdminError, contexts.ContextError) as exc:
        _fail(exc)


# -- organizations ------------------------------------------------------------

class OrganizationCreate(StrictModel):
    name: str = Field(min_length=2, max_length=120)


@router.post("/organizations", status_code=201)
def create_organization(payload: OrganizationCreate, response: Response):
    """Create an organization. The creator becomes its first owner and the
    request's context moves into it."""
    p = current()
    if p.kind != "user":
        raise HTTPException(status_code=401, detail="Sign in first.")
    org = _run(contexts.create_firm, p.user_id, payload.name)
    active = switch_to(get_current_context(), p, org["uid"], response)
    return {"organization": {"uid": org["uid"], "name": org["name"]}, "active": active}


# -- members ------------------------------------------------------------------

@router.get("/org/members")
def members():
    return {"results": _run(admin.list_members, current())}


class InviteRequest(StrictModel):
    email: str = Field(min_length=3, max_length=254)
    role: str
    team_uids: list[str] = Field(default_factory=list, max_length=20)
    title: str | None = Field(default=None, max_length=120)


@router.post("/org/invitations", status_code=201)
def invite(payload: InviteRequest):
    return _run(admin.invite, current(), email=payload.email, role_key=payload.role,
                team_uids=payload.team_uids, title=payload.title)


@router.get("/org/invitations")
def invitations():
    return {"results": _run(admin.list_invitations, current())}


@router.delete("/org/invitations/{uid}", status_code=204)
def revoke_invitation(uid: str):
    _run(admin.revoke_invitation, current(), uid)
    return Response(status_code=204)


class MemberPatch(StrictModel):
    role: str | None = None
    title: str | None = Field(default=None, max_length=120)
    seat_status: Literal["active", "inactive"] | None = None
    ends_at: datetime | None = None
    clear_ends_at: bool = False


@router.patch("/org/members/{user_uid}")
def update_member(user_uid: str, payload: MemberPatch):
    ends: Any = "keep"
    if payload.clear_ends_at:
        ends = None
    elif payload.ends_at is not None:
        ends = payload.ends_at
    return _run(admin.update_member, current(), user_uid, role_key=payload.role, title=payload.title,
                seat_status=payload.seat_status, ends_at=ends)


class StatusRequest(StrictModel):
    status: Literal["active", "suspended"]
    reason: str | None = Field(default=None, max_length=500)


@router.post("/org/members/{user_uid}/status")
def member_status(user_uid: str, payload: StatusRequest):
    return _run(admin.set_member_status, current(), user_uid, payload.status, reason=payload.reason)


class OffboardRequest(StrictModel):
    successor_uid: str | None = None
    revoke_shares: bool = False
    reason: str | None = Field(default=None, max_length=500)


@router.post("/org/members/{user_uid}/offboard")
def offboard(user_uid: str, payload: OffboardRequest):
    return _run(admin.offboard, current(), user_uid, successor_uid=payload.successor_uid,
                revoke_shares=payload.revoke_shares, reason=payload.reason)


# -- invitations (the invitee's side) ------------------------------------------

@router.get("/invitations/{token}")
def invitation_preview(token: str):
    return _run(admin.invitation_preview, token)


class InvitationResponse(StrictModel):
    accept: bool


@router.post("/invitations/{token}")
def respond(token: str, payload: InvitationResponse, response: Response):
    p = current()
    result = _run(admin.respond_to_invitation, p, token, accept=payload.accept)
    if result.get("accepted"):
        # Move into the organization just joined.
        result["active"] = switch_to(get_current_context(), p, result["context"]["uid"], response)
    return result


# -- roles and profiles ---------------------------------------------------------

@router.get("/org/roles")
def roles():
    return {"results": _run(admin.list_roles, current())}


class RoleCreate(StrictModel):
    name: str = Field(min_length=2, max_length=60)
    based_on: str
    description: str | None = Field(default=None, max_length=300)


@router.post("/org/roles", status_code=201)
def create_role(payload: RoleCreate):
    return _run(admin.create_role, current(), name=payload.name, based_on=payload.based_on,
                description=payload.description)


class ProfilePatch(StrictModel):
    rules: dict
    reason: str | None = Field(default=None, max_length=500)


@router.put("/org/profiles/{profile_uid}")
def update_profile(profile_uid: str, payload: ProfilePatch):
    return _run(admin.update_profile, current(), profile_uid, payload.rules, reason=payload.reason)


# -- teams ---------------------------------------------------------------------

@router.get("/org/teams")
def teams():
    return {"results": _run(admin.list_teams, current())}


class TeamCreate(StrictModel):
    name: str = Field(min_length=2, max_length=80)
    description: str | None = Field(default=None, max_length=300)
    kind: Literal["team", "practice_group"] = "team"


@router.post("/org/teams", status_code=201)
def create_team(payload: TeamCreate):
    return _run(admin.create_team, current(), name=payload.name, description=payload.description,
                kind=payload.kind)


@router.delete("/org/teams/{team_uid}", status_code=204)
def archive_team(team_uid: str):
    _run(admin.archive_team, current(), team_uid)
    return Response(status_code=204)


@router.put("/org/teams/{team_uid}/members/{user_uid}", status_code=204)
def add_team_member(team_uid: str, user_uid: str):
    _run(admin.set_team_member, current(), team_uid, user_uid, member=True)
    return Response(status_code=204)


@router.delete("/org/teams/{team_uid}/members/{user_uid}", status_code=204)
def remove_team_member(team_uid: str, user_uid: str):
    _run(admin.set_team_member, current(), team_uid, user_uid, member=False)
    return Response(status_code=204)


# -- matter participants -----------------------------------------------------------

@router.get("/org/matters")
def matter_register(q: str | None = Query(default=None, max_length=100), limit: int = Query(100, ge=1, le=500)):
    return {"results": _run(admin.matter_register, current(), q=q, limit=limit)}


@router.get("/matters/{matter_uid}/participants")
def participants(matter_uid: str):
    return {"results": _run(admin.list_participants, current(), matter_uid)}


class AssignRequest(StrictModel):
    subject_type: Literal["user", "team"]
    subject_uid: str
    role: str
    features: list[str] | None = None
    ends_at: datetime | None = None
    reason: str | None = Field(default=None, max_length=500)


@router.post("/matters/{matter_uid}/participants", status_code=201)
def assign(matter_uid: str, payload: AssignRequest):
    return _run(admin.assign, current(), matter_uid, subject_type=payload.subject_type,
                subject_uid=payload.subject_uid, role=payload.role, features=payload.features,
                ends_at=payload.ends_at, reason=payload.reason)


@router.delete("/matters/{matter_uid}/participants/{assignment_uid}", status_code=204)
def end_assignment(matter_uid: str, assignment_uid: str):
    _run(admin.end_assignment, current(), matter_uid, assignment_uid)
    return Response(status_code=204)


# -- grants and walls ------------------------------------------------------------

@router.get("/org/grants")
def grants():
    return {"results": _run(admin.list_grants, current())}


class GrantCreate(StrictModel):
    subject_type: Literal["user", "team", "role"]
    subject_uid: str
    effect: Literal["allow", "deny"]
    verbs: list[str] = Field(min_length=1, max_length=20)
    scope_type: Literal["organization", "matter", "feature", "resource"]
    matter_uid: str | None = None
    feature: str | None = None
    resource_type: str | None = None
    resource_uid: str | None = None
    clearance: str | None = None
    expires_at: datetime | None = None
    reason: str | None = Field(default=None, max_length=500)


@router.post("/org/grants", status_code=201)
def create_grant(payload: GrantCreate):
    return _run(admin.create_grant, current(), **payload.model_dump())


@router.delete("/org/grants/{grant_uid}", status_code=204)
def revoke_grant(grant_uid: str, reason: str | None = Query(default=None, max_length=500)):
    _run(admin.revoke_grant, current(), grant_uid, reason=reason)
    return Response(status_code=204)


@router.get("/org/walls")
def walls():
    return {"results": _run(admin.list_walls, current())}


class WallMember(StrictModel):
    subject_type: Literal["user", "team"]
    uid: str


class WallCreate(StrictModel):
    title: str = Field(min_length=2, max_length=120)
    matter_uid: str
    members: list[WallMember] = Field(min_length=1, max_length=100)
    reason: str | None = Field(default=None, max_length=500)


@router.post("/org/walls", status_code=201)
def create_wall(payload: WallCreate):
    return _run(admin.create_wall, current(), title=payload.title, matter_uid=payload.matter_uid,
                members=[m.model_dump() for m in payload.members], reason=payload.reason)


@router.delete("/org/walls/{wall_uid}", status_code=204)
def remove_wall(wall_uid: str, reason: str | None = Query(default=None, max_length=500)):
    _run(admin.remove_wall, current(), wall_uid, reason=reason)
    return Response(status_code=204)


# -- policy, audit, access review ---------------------------------------------------

@router.get("/org/policy")
def policy():
    return _run(admin.get_policy, current())


class PolicyPatch(StrictModel):
    changes: dict
    reason: str | None = Field(default=None, max_length=500)


@router.patch("/org/policy")
def update_policy(payload: PolicyPatch):
    return _run(admin.update_policy, current(), payload.changes, reason=payload.reason)


@router.get("/org/audit")
def audit(limit: int = Query(100, ge=1, le=200), before_id: int | None = None, action: str | None = None,
          actor_uid: str | None = None, decision: Literal["ALLOW", "DENY"] | None = None):
    return _run(admin.list_audit, current(), limit=limit, before_id=before_id, action=action,
                actor_uid=actor_uid, decision=decision)


@router.get("/org/access-review/resources/{resource_type}/{resource_uid}")
def who_can_access(resource_type: Literal["matter", "document", "artifact", "session", "event"], resource_uid: str):
    return _run(admin.who_can_access, current(), resource_type, resource_uid)


@router.get("/org/access-review/users/{user_uid}")
def what_can_user_access(user_uid: str):
    return _run(admin.what_can_user_access, current(), user_uid)


@router.get("/org/explain")
def explain(user_uid: str, action: str, resource_type: Literal["matter", "document", "artifact", "session", "event"],
            resource_uid: str):
    return _run(admin.explain, current(), user_uid, action, resource_type, resource_uid)


# -- seats, entitlement and the organization's own lifecycle ------------------

@router.get("/org/seats")
def seats():
    """Purchased, used, pending and available. `member.view`."""
    return _run(admin.seat_summary, current())


class SeatLimitRequest(StrictModel):
    # None means unlimited, and is only accepted when the plan says so.
    limit: int | None = Field(default=None, ge=0, le=100000)
    reason: str | None = Field(default=None, max_length=500)


@router.patch("/org/seats")
def set_seats(payload: SeatLimitRequest):
    return _run(admin.set_seat_limit, current(), payload.limit, reason=payload.reason)


@router.get("/org/entitlement")
def entitlement():
    """What this workspace's plan includes, and how its seats stand."""
    return _run(admin.entitlement, current())


class LifecycleRequest(StrictModel):
    state: Literal["active", "suspended", "archived"]
    reason: str | None = Field(default=None, max_length=500)


@router.post("/org/lifecycle")
def lifecycle(payload: LifecycleRequest):
    return _run(admin.change_lifecycle, current(), payload.state, reason=payload.reason)


class OwnershipTransfer(StrictModel):
    successor_uid: str = Field(min_length=8, max_length=64)
    # The person transferring stays an admin by default, so they are not left
    # unable to work in the organization they just handed over.
    keep_role: bool = True
    reason: str | None = Field(default=None, max_length=500)


@router.post("/org/ownership/transfer")
def transfer_ownership(payload: OwnershipTransfer):
    return _run(admin.transfer_ownership, current(), payload.successor_uid,
                keep_role=payload.keep_role, reason=payload.reason)


@router.post("/org/invitations/{uid}/resend")
def resend_invitation(uid: str):
    """Queue the invitation again with a fresh link. The earlier link stops working."""
    return _run(admin.resend_invitation, current(), uid)


@router.get("/org/diagnostics/users/{user_uid}")
def diagnose_user(user_uid: str):
    """Why this person can or cannot work here: membership, seat, role, teams,
    the plan's features and the access mode — and nothing about matters the
    administrator cannot see themselves."""
    return _run(admin.diagnose, current(), user_uid)


# -- bulk administration ------------------------------------------------------

class BulkRequest(StrictModel):
    """Many items, one operation, per-item results.

    Each item goes through the same function the single-item endpoint calls, so
    the capability, the escalation guard, the ethical wall, the seat
    reservation and the audit event are identical. There is no bulk shortcut.
    """
    items: list[dict] = Field(min_length=1, max_length=500)
    idempotency_key: str = Field(min_length=3, max_length=200)
    stop_on_error: bool = False


@router.post("/org/bulk/{kind}", status_code=201)
def bulk(kind: Literal["invitations", "assignments", "archive"], payload: BulkRequest):
    from Backend.provisioning import bulk as bulk_ops

    return bulk_ops.run(current(), kind=kind, items=payload.items,
                        idempotency_key=payload.idempotency_key, stop_on_error=payload.stop_on_error)


@router.get("/org/bulk")
def bulk_runs(limit: int = Query(25, ge=1, le=100)):
    from Backend.provisioning import bulk as bulk_ops

    return {"results": bulk_ops.listing(current(), limit=limit)}


@router.get("/org/bulk/{run_uid}")
def bulk_detail(run_uid: str):
    from Backend.provisioning import bulk as bulk_ops

    return bulk_ops.detail(current(), run_uid)
