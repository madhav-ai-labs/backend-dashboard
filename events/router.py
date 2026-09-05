from __future__ import annotations

from typing import Any, Optional

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from Backend.events.service import count_events, create_event, delete_event, get_event, list_events, update_event

router = APIRouter(prefix="/events", tags=["Calendar Events"])


class EventCreate(BaseModel):
    title: str
    # ISO 8601. `all_day` events ignore the time component.
    starts_at: str
    ends_at: Optional[str] = None
    all_day: bool = False
    # Enum key only — the colour/glyph for each type lives in the frontend.
    event_type: str = "task"
    status: str = "scheduled"
    matter_uid: Optional[str] = None
    location: Optional[str] = None
    assignees: list[str] = Field(default_factory=list)
    notes: Optional[str] = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class EventPatch(BaseModel):
    """Partial update — every field optional, omitted fields untouched."""

    title: Optional[str] = None
    starts_at: Optional[str] = None
    ends_at: Optional[str] = None
    all_day: Optional[bool] = None
    event_type: Optional[str] = None
    status: Optional[str] = None
    matter_uid: Optional[str] = None
    location: Optional[str] = None
    assignees: Optional[list[str]] = None
    notes: Optional[str] = None
    metadata: Optional[dict[str, Any]] = None


@router.get("")
def list_(
    matter_uid: str | None = None,
    start: str | None = Query(None, description="ISO datetime; inclusive lower bound on starts_at"),
    end: str | None = Query(None, description="ISO datetime; inclusive upper bound on starts_at"),
    limit: int = Query(500, ge=1, le=1000),
    offset: int = Query(0, ge=0),
    count_only: bool = Query(False, description="Return only the count, with no rows and no limit"),
):
    if count_only:
        return {"count": count_events(matter_uid, start, end)}
    return {"results": list_events(matter_uid, start, end, limit, offset)}


@router.post("")
def create(payload: EventCreate):
    return create_event(
        payload.title,
        payload.starts_at,
        event_type=payload.event_type,
        status=payload.status,
        ends_at=payload.ends_at,
        all_day=payload.all_day,
        matter_uid=payload.matter_uid,
        location=payload.location,
        assignees=payload.assignees,
        notes=payload.notes,
        metadata=payload.metadata,
    )


@router.get("/{event_uid}")
def get(event_uid: str):
    event = get_event(event_uid)
    if not event:
        raise HTTPException(status_code=404, detail="Event not found")
    return event


@router.patch("/{event_uid}")
def patch(event_uid: str, payload: EventPatch):
    # `exclude_unset` matters: it distinguishes "clear the matter" (explicit
    # null) from "leave the matter alone" (field absent).
    event = update_event(event_uid, payload.model_dump(exclude_unset=True))
    if not event:
        raise HTTPException(status_code=404, detail="Event not found")
    return event


@router.delete("/{event_uid}")
def delete(event_uid: str):
    if not delete_event(event_uid):
        raise HTTPException(status_code=404, detail="Event not found")
    return {"deleted": True, "event_uid": event_uid}
