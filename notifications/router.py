from __future__ import annotations

from typing import List

from fastapi import APIRouter, Query
from pydantic import BaseModel, Field

from Backend.notifications.service import count_items, list_items, mark_all_read, mark_read

router = APIRouter(prefix="/notifications", tags=["Notifications"])


class ReadRequest(BaseModel):
    notification_uids: List[str] = Field(default_factory=list)


@router.get("")
def list_(
    status: str = Query("all", pattern="^(unread|read|all)$"),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    count_only: bool = Query(False, description="Return only the count, with no rows and no limit"),
):
    """The feed. `count_only` is what the bell's unread badge reads, so it never
    pulls rows just to count them."""
    if count_only:
        return {"count": count_items(status)}
    return {"results": list_items(status, limit, offset)}


@router.post("/read")
def read(payload: ReadRequest):
    return {"updated": mark_read(payload.notification_uids)}


@router.post("/read-all")
def read_all():
    return {"updated": mark_all_read()}
