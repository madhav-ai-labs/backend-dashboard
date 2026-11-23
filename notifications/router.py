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
    """The feed.

    `count_only` answers the same question as the list without returning rows.
    It carries `exact`: counting means authorizing each candidate row, so the
    count stops after a ceiling and reports `exact: false` rather than handing
    back a floor dressed as a total. (The bell does **not** read this — it
    derives its unread badge from the items it already fetched. The docstring
    said otherwise for a while, which is worth knowing before optimising for a
    caller that does not exist.)
    """
    if count_only:
        count, exact = count_items(status)
        return {"count": count, "exact": exact}
    return {"results": list_items(status, limit, offset)}


@router.post("/read")
def read(payload: ReadRequest):
    return {"updated": mark_read(payload.notification_uids)}


@router.post("/read-all")
def read_all():
    return {"updated": mark_all_read()}
