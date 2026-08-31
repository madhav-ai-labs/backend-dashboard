from __future__ import annotations

from fastapi import APIRouter, Query

from Backend.db import fetch_all, rows_to_jsonable
from Backend.services.dev_context import get_dev_context

router = APIRouter(prefix="/organizations", tags=["Organization"])


@router.get("/members")
def members(limit: int = Query(100, ge=1, le=500)):
    """
    The practice's people.

    Feeds the Cabin's Team panel, the calendar's People view and assignee
    avatars — all of which previously read from a hardcoded `TEAM` array in the
    frontend. Only `active` memberships are returned.
    """
    ctx = get_dev_context()
    rows = fetch_all(
        """
        SELECT u.user_uid::text, u.full_name, u.email, om.role, om.status
        FROM organization_members om
        JOIN app_users u ON u.id = om.user_id
        WHERE om.organization_id = %s AND om.status = 'active'
        ORDER BY u.full_name NULLS LAST, u.email
        LIMIT %s
        """,
        [ctx["organization_id"], limit],
    )
    return {"results": rows_to_jsonable(rows)}
