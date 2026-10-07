"""External sharing — the member's side (/shares) and Madhav.ai's (/platform)."""
from __future__ import annotations

from datetime import datetime
from typing import Literal

from fastapi import APIRouter, Query
from pydantic import BaseModel, Field

from Backend.authz.guard import principal as current
from Backend.sharing import service
from Backend.security.models import StrictModel

router = APIRouter(tags=["Sharing"])


class ShareCreate(StrictModel):
    resource_type: Literal["artifact", "document"]
    resource_uid: str
    email: str = Field(min_length=3, max_length=254)
    verbs: list[Literal["view", "comment", "download"]] = Field(default_factory=lambda: ["view"], max_length=3)
    message: str | None = Field(default=None, max_length=1000)


@router.get("/shares/limits")
def limits():
    """The platform's share durations, for the share dialog."""
    current()
    return service.share_limits()


@router.post("/shares", status_code=201)
def create(payload: ShareCreate):
    return service.create_share(current(), resource_type=payload.resource_type, resource_uid=payload.resource_uid,
                                email=payload.email, verbs=list(payload.verbs), message=payload.message)


@router.get("/shares")
def list_(resource_type: Literal["artifact", "document"] | None = None, resource_uid: str | None = None,
          include_inactive: bool = False):
    p = current()
    if resource_type and resource_uid:
        return {"results": service.list_for_resource(p, resource_type, resource_uid)}
    return {"results": service.list_for_context(p, include_inactive=include_inactive)}


class RevokeRequest(StrictModel):
    reason: str | None = Field(default=None, max_length=500)


@router.post("/shares/{share_uid}/revoke")
def revoke(share_uid: str, payload: RevokeRequest | None = None):
    return service.revoke(current(), share_uid, reason=payload.reason if payload else None)


class ReduceRequest(StrictModel):
    expires_at: datetime
    reason: str | None = Field(default=None, max_length=500)


@router.post("/shares/{share_uid}/reduce")
def reduce(share_uid: str, payload: ReduceRequest):
    return service.reduce(current(), share_uid, expires_at=payload.expires_at, reason=payload.reason)


@router.get("/shares/{share_uid}/comments")
def comments(share_uid: str):
    return {"results": service.list_comments(current(), share_uid)}


class CommentCreate(StrictModel):
    body: str = Field(min_length=1, max_length=5000)


@router.post("/shares/{share_uid}/comments", status_code=201)
def comment(share_uid: str, payload: CommentCreate):
    return service.add_comment(current(), share_uid, payload.body)


# -- platform ---------------------------------------------------------------------

@router.get("/platform/share-settings")
def platform_settings():
    return service.get_platform_settings(current())


class SettingsPatch(StrictModel):
    default_days: int | None = Field(default=None, ge=1, le=service.PLATFORM_HARD_MAX_DAYS)
    max_days: int | None = Field(default=None, ge=1, le=service.PLATFORM_HARD_MAX_DAYS)
    allowed_resource_types: list[Literal["artifact", "document"]] | None = None
    reason: str | None = Field(default=None, max_length=500)


@router.patch("/platform/share-settings")
def update_platform_settings(payload: SettingsPatch):
    return service.update_platform_settings(current(), default_days=payload.default_days, max_days=payload.max_days,
                                            allowed_resource_types=payload.allowed_resource_types,
                                            reason=payload.reason)


@router.get("/platform/external-identities")
def find_identity(email: str = Query(min_length=3, max_length=254)):
    return service.platform_find(current(), email=email)


class ExtendRequest(StrictModel):
    days: float = Field(gt=0, le=service.PLATFORM_HARD_MAX_DAYS)
    reason: str = Field(min_length=3, max_length=500)


@router.post("/platform/shares/{share_uid}/extend")
def extend(share_uid: str, payload: ExtendRequest):
    return service.extend(current(), share_uid, days=payload.days, reason=payload.reason)


class TrialRequest(StrictModel):
    email: str = Field(min_length=3, max_length=254)
    ends_at: datetime
    reason: str = Field(min_length=3, max_length=500)


@router.post("/platform/external-identities/trial")
def adjust_trial(payload: TrialRequest):
    return service.adjust_trial(current(), email=payload.email, ends_at=payload.ends_at, reason=payload.reason)
