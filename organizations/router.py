from __future__ import annotations

from fastapi import APIRouter, Query

from Backend.authz import admin
from Backend.authz.guard import principal

router = APIRouter(prefix="/organizations", tags=["Organization"])


@router.get("/members")
def members(limit: int = Query(100, ge=1, le=500)):
    """
    The practice's people.

    Feeds the Cabin's Team panel, the calendar's People view and assignee
    avatars. Only `active` memberships are returned, and only to callers who may
    see the directory (`member.view`, and the organization's directory policy).
    In a Personal context the only person is its owner.
    """
    people = [m for m in admin.list_members(principal()) if m.get("status") == "active"]
    return {"results": [{"user_uid": m["user_uid"], "full_name": m.get("full_name"), "email": m.get("email"),
                         "role": m.get("role"), "role_name": m.get("role_name"), "title": m.get("title"),
                         "status": m.get("status")} for m in people[:limit]]}
