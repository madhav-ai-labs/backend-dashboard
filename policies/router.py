"""Reading a notice needs no account; accepting one does.

    GET  /policies                  the published documents (no text)
    GET  /policies/pending          the ones the signed-in person still has to accept
    GET  /policies/{key}            one published document, with its text
    POST /policies/{key}/accept     record acceptance of the version named

The reading routes are reachable without a session (`auth/middleware.py`): a
person has to be able to read the terms before creating an account, and to come
back to them afterwards without signing in.
"""
from __future__ import annotations

from fastapi import APIRouter
from pydantic import Field

from Backend.auth.context import get_current_context
from Backend.config import get_settings
from Backend.policies import service
from Backend.security.models import StrictModel
from Backend.security.request_context import get_request_id

router = APIRouter(prefix="/policies", tags=["Policies"])


class AcceptRequest(StrictModel):
    version: str = Field(min_length=1, max_length=40)


@router.get("")
def list_policies():
    return {"results": service.listing(),
            # Who a person writes to about their data. Absent until configured.
            "contact": get_settings().privacy_contact_email or None}


@router.get("/pending")
def pending_policies():
    ctx = get_current_context()
    return {"results": service.pending(int(ctx["user_id"]))}


@router.get("/{key}")
def read_policy(key: str):
    return service.get(key)


@router.post("/{key}/accept")
def accept_policy(key: str, payload: AcceptRequest):
    ctx = get_current_context()
    return service.accept(int(ctx["user_id"]), key, payload.version,
                          organization_id=ctx.get("organization_id"), request_ref=get_request_id())
