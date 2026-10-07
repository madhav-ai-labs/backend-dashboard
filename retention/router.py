"""Retention and legal-hold endpoints.

    GET   /org/retention                            the workspace's windows and counts
    GET   /org/retention/items                       what is archived, scheduled or removed
    POST  /org/retention/organization                archive or mark the whole workspace
    POST  /org/retention/items/{type}/{uid}          archive / mark / restore one item
    POST  /org/retention/items/{type}/{uid}/purge    remove the payload (refuses under a hold)

    GET    /org/legal-holds                          the holds in force
    POST   /org/legal-holds                          place one
    DELETE /org/legal-holds/{uid}                    release one (reason required)

`policy.manage` holds the governance decisions; moving one item through its
states is authorized **per item** through the engine, so retention can never
reach something the caller could not otherwise touch.
"""
from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Query
from pydantic import BaseModel, Field

from Backend.authz import guard
from Backend.retention import deletion, holds, service
from Backend.retention.holds import HoldError
from Backend.retention.service import RetentionError
from Backend.security.models import StrictModel

router = APIRouter(tags=["Retention"])

ResourceType = Literal["matter", "document", "artifact", "session", "event"]


class ItemState(StrictModel):
    state: Literal["active", "archived", "marked_for_deletion"]
    reason: str = Field(default="", max_length=500)


class OrganizationState(StrictModel):
    state: Literal["active", "archived", "marked_for_deletion"]
    reason: str = Field(default="", max_length=500)


class PurgeRequest(StrictModel):
    # Typed back by the operator: this is the one irreversible action here.
    confirm: Literal["remove the data"]
    reason: str = Field(default="", max_length=500)


class HoldRequest(StrictModel):
    title: str = Field(min_length=3, max_length=200)
    reason: str = Field(min_length=10, max_length=2000)
    matter_uid: str | None = Field(default=None, max_length=64)
    resources: list[dict] | None = None
    reference: str | None = Field(default=None, max_length=120)
    until: str | None = None


class ReleaseRequest(StrictModel):
    reason: str = Field(min_length=10, max_length=2000)


@router.get("/org/retention")
def get_policy():
    return service.policy(guard.principal())


@router.post("/org/retention/organization")
def set_organization_state(payload: OrganizationState):
    return service.set_organization_state(guard.principal(), payload.state, reason=payload.reason)


@router.get("/org/retention/items")
def list_items(state: Literal["archived", "marked_for_deletion", "deleted"] = "marked_for_deletion",
               limit: int = Query(default=200, ge=1, le=500)):
    """What is archived, scheduled for deletion or removed here. An item that
    travels with a matter is counted on the matter's row, not listed apart."""
    return {"results": deletion.listing(guard.principal(), state=state, limit=limit)}


@router.post("/org/retention/items/{resource_type}/{uid}")
def set_item_state(resource_type: ResourceType, uid: str, payload: ItemState):
    return service.schedule(guard.principal(), resource_type, uid, state=payload.state, reason=payload.reason)


@router.post("/org/retention/items/{resource_type}/{uid}/purge")
def purge_item(resource_type: ResourceType, uid: str, payload: PurgeRequest):
    """Remove the payload. Refuses unless the item is marked, its date has
    passed, and no legal hold covers it."""
    return service.purge(guard.principal(), resource_type, uid, reason=payload.reason)


@router.get("/org/legal-holds")
def list_holds(include_released: bool = Query(default=False)):
    return {"results": holds.list_holds(guard.principal(), include_released=include_released)}


@router.post("/org/legal-holds", status_code=201)
def place_hold(payload: HoldRequest):
    from datetime import datetime

    until = None
    if payload.until:
        try:
            until = datetime.fromisoformat(payload.until)
        except ValueError:
            raise HoldError("invalid", "That date could not be read.", status=422) from None
    return holds.place(guard.principal(), title=payload.title, reason=payload.reason,
                       matter_uid=payload.matter_uid, resources=payload.resources,
                       reference=payload.reference, until=until)


@router.delete("/org/legal-holds/{uid}")
def release_hold(uid: str, payload: ReleaseRequest):
    return holds.release(guard.principal(), uid, reason=payload.reason)


def retention_error_handler(_request, exc: RetentionError):
    from fastapi.responses import JSONResponse

    return JSONResponse(status_code=exc.status, content={"detail": {"code": exc.code, "message": exc.message}})


def hold_error_handler(_request, exc: HoldError):
    from fastapi.responses import JSONResponse

    return JSONResponse(status_code=exc.status, content={"detail": {"code": exc.code, "message": exc.message}})
