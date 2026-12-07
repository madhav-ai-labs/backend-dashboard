"""Outbound webhooks — the firm's integration settings.

    /webhooks/config                     what the screen needs before rendering
    /webhooks/endpoints                  list, create
    /webhooks/endpoints/{uid}            update, delete
    /webhooks/endpoints/{uid}/rotate     a new secret, shown once
    /webhooks/endpoints/{uid}/test       queue a test delivery
    /webhooks/endpoints/{uid}/deliveries what was sent, and what came back

There is deliberately **no inbound route**. Nothing here accepts a call from a
tenant's automation, and nothing issues a credential that could make one. The
only direction is out.

`/config` answers for an unconfigured deployment rather than refusing, so the
screen can explain what is missing instead of showing an error.
"""
from __future__ import annotations

from fastapi import APIRouter, Query
from pydantic import Field

from Backend.security.models import StrictModel
from Backend.webhooks import endpoints as service

router = APIRouter(prefix="/webhooks", tags=["Integrations"])


class EndpointCreate(StrictModel):
    url: str = Field(min_length=1, max_length=400)
    description: str = Field(default="", max_length=200)
    event_types: list[str] = Field(default_factory=list)


class EndpointUpdate(StrictModel):
    url: str | None = Field(default=None, max_length=400)
    description: str | None = Field(default=None, max_length=200)
    event_types: list[str] | None = None
    status: str | None = None
    expected_version: int | None = None


@router.get("/config")
def webhook_config():
    return service.config()


@router.get("/endpoints")
def list_endpoints():
    return service.list_endpoints()


@router.post("/endpoints", status_code=201)
def create_endpoint(body: EndpointCreate):
    return service.create(body.url, description=body.description, event_types=body.event_types)


@router.patch("/endpoints/{uid}")
def update_endpoint(uid: str, body: EndpointUpdate):
    changes = {}
    if body.url is not None:
        changes["url"] = body.url
    if body.description is not None:
        changes["description"] = body.description
    if body.event_types is not None:
        changes["eventTypes"] = body.event_types
    if body.status is not None:
        changes["status"] = body.status
    return service.update(uid, changes, expected_version=body.expected_version)


@router.delete("/endpoints/{uid}")
def delete_endpoint(uid: str):
    return service.remove(uid)


@router.post("/endpoints/{uid}/rotate")
def rotate_secret(uid: str):
    return service.rotate(uid)


@router.post("/endpoints/{uid}/test")
def test_endpoint(uid: str):
    return service.send_test(uid)


@router.get("/endpoints/{uid}/deliveries")
def endpoint_deliveries(uid: str, limit: int = Query(default=30, ge=1, le=100)):
    return service.deliveries(uid, limit=limit)
