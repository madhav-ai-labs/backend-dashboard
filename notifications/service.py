"""In-app notifications: the feed, its unread count, and the producers.

`notify()` is called from the points that already write -- an event is created,
a document finishes uploading, a matter is added. Like `services.audit`, it is
best-effort: a notification failing is not a reason for an upload to fail.

It swallows everything except `NotAuthenticated`, which means the caller has no
identity at all. Suppressing that turns an out-of-request producer into a silent
no-op -- reporting success and writing nothing -- which is worse than failing.

IMPORTANT: `type` is an enum key and nothing more. The label, icon and colour
belong to the frontend (`NOTIFICATION_TYPES`), and so do the "2h ago" string
and the Today/Yesterday/Earlier grouping, both derived from `created_at`.
Storing any of that here is how five previous display bugs happened -- a mapper
collapsed frontend variety into one hardcoded value and quietly stripped the
design.
"""
from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional

from Backend.auth.context import NotAuthenticated, get_current_context
from Backend.db import execute, fetch_all, fetch_one, to_jsonable

log = logging.getLogger("madhav.notifications")

# Must match the CHECK constraint in schema/notifications.sql and the keys of
# NOTIFICATION_TYPES in the frontend. scratchpad/contract-check.mjs guards the
# other direction.
TYPES = ("hearing", "deadline", "case-update", "mention", "document", "system")

_SELECT = """
    notification_uid::text AS notification_uid,
    type, title, body, href, entity_type, entity_uid,
    read_at, created_at
"""


# -- Producing --------------------------------------------------------------

def notify(
    type_: str,
    title: str,
    *,
    body: str = "",
    href: Optional[str] = None,
    entity_type: Optional[str] = None,
    entity_uid: Optional[str] = None,
    organization_id: Optional[int] = None,
    user_id: Optional[int] = None,
    dedupe: bool = True,
) -> None:
    """Record something worth telling the user about.

    Best-effort by design: a notification failing is not a reason for an
    upload to fail. The one exception is NotAuthenticated, which means the
    caller has no identity at all -- that is a programming error, not a
    transient failure, and swallowing it turns an out-of-request producer
    into a silent no-op that reports success and writes nothing.
    """
    try:
        if type_ not in TYPES:
            log.warning("Ignoring notification with unknown type %r", type_)
            return
        if organization_id is None or user_id is None:
            ctx = get_current_context()
            organization_id = organization_id if organization_id is not None else int(ctx["organization_id"])
            user_id = user_id if user_id is not None else int(ctx["user_id"])

        # A matter edited five times should not ring the bell five times.
        if dedupe and entity_type and entity_uid:
            existing = fetch_one(
                """
                SELECT id FROM notifications
                WHERE organization_id = %s AND entity_type = %s AND entity_uid = %s AND type = %s
                """,
                [organization_id, entity_type, entity_uid, type_],
            )
            if existing:
                return

        execute(
            """
            INSERT INTO notifications(organization_id, user_id, type, title, body, href, entity_type, entity_uid)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            """,
            [organization_id, user_id, type_, title, body or "", href, entity_type, entity_uid],
        )
    except NotAuthenticated:
        # Never swallowed. A script or job that reaches here has no identity,
        # and reporting success while writing nothing is the worst outcome.
        raise
    except Exception as exc:
        # Same rule as services/audit.py -- this must never break a product flow.
        log.debug("notify() suppressed: %s", exc)


# -- Reading ----------------------------------------------------------------

def _filters(status: str) -> tuple[str, List[Any]]:
    """The WHERE shared by the list and the count, so the two cannot disagree."""
    ctx = get_current_context()
    where = "organization_id = %s AND (user_id = %s OR user_id IS NULL)"
    params: List[Any] = [ctx["organization_id"], ctx["user_id"]]
    if status == "unread":
        where += " AND read_at IS NULL"
    elif status == "read":
        where += " AND read_at IS NOT NULL"
    return where, params


def list_items(status: str = "all", limit: int = 50, offset: int = 0) -> List[Dict[str, Any]]:
    where, params = _filters(status)
    return to_jsonable(
        fetch_all(
            f"SELECT {_SELECT} FROM notifications WHERE {where} ORDER BY created_at DESC, id DESC LIMIT %s OFFSET %s",
            params + [limit, offset],
        )
    )


def count_items(status: str = "all") -> int:
    where, params = _filters(status)
    row = fetch_one(f"SELECT COUNT(*) AS n FROM notifications WHERE {where}", params)
    return int((row or {}).get("n") or 0)


def mark_read(uids: List[str]) -> int:
    if not uids:
        return 0
    ctx = get_current_context()
    rows = execute(
        """
        UPDATE notifications SET read_at = NOW()
        WHERE organization_id = %s AND (user_id = %s OR user_id IS NULL)
          AND read_at IS NULL AND notification_uid::text = ANY(%s)
        RETURNING id
        """,
        [ctx["organization_id"], ctx["user_id"], list(uids)],
        returning=True,
    )
    return len(rows or [])


def mark_all_read() -> int:
    ctx = get_current_context()
    rows = execute(
        """
        UPDATE notifications SET read_at = NOW()
        WHERE organization_id = %s AND (user_id = %s OR user_id IS NULL) AND read_at IS NULL
        RETURNING id
        """,
        [ctx["organization_id"], ctx["user_id"]],
        returning=True,
    )
    return len(rows or [])
