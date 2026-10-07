from __future__ import annotations

from typing import Any

from Backend.authz import guard
from Backend.db import as_jsonb, execute, fetch_all, fetch_one, rows_to_jsonable, to_jsonable
from Backend.notifications import producers
from Backend.services.audit import audit_event
from Backend.auth.context import get_current_context

# Every read returns the matter's uid and title alongside the event so the
# calendar can label an event with its matter without a second round trip.
_SELECT = """
    e.id,
    e.event_uid::text,
    e.matter_id,
    e.title,
    e.event_type,
    e.status,
    e.starts_at,
    e.ends_at,
    e.all_day,
    e.location,
    e.assignees,
    e.notes,
    e.metadata,
    e.classification,
    e.created_at,
    e.updated_at,
    m.matter_uid::text,
    m.title AS matter_title
"""


def _matter_id(matter_uid: str | None) -> int | None:
    """The matter an event may be filed under: one the caller may add calendar entries to."""
    matter = guard.create_in("event", matter_uid, feature="calendar")
    return matter.id if matter else None


def _event_filters(
    matter_uid: str | None, start: str | None, end: str | None
) -> tuple[str, list[Any]]:
    """The WHERE shared by the list and the count, so the two cannot disagree."""
    from Backend.retention.service import listed

    where, scope_params = guard.scope("event", "view", "e")
    where += f" AND {listed('e')}"
    params: list[Any] = list(scope_params)
    if matter_uid:
        where += " AND m.matter_uid::text = %s"
        params.append(matter_uid)
    if start:
        where += " AND e.starts_at >= %s"
        params.append(start)
    if end:
        where += " AND e.starts_at <= %s"
        params.append(end)
    return where, params


def count_events(
    matter_uid: str | None = None, start: str | None = None, end: str | None = None
) -> int:
    """
    An exact count for the Calendar nav badge -- no rows, no limit.

    With only `start` set this is "how many events from now on", which is what a
    badge on a calendar should say.
    """
    where, params = _event_filters(matter_uid, start, end)
    row = fetch_one(
        f"""
        SELECT COUNT(*) AS count
        FROM workspace_events e
        LEFT JOIN workspace_matters m ON m.id = e.matter_id
        WHERE {where}
        """,
        params,
    )
    return int(row["count"]) if row else 0


def list_events(
    matter_uid: str | None = None,
    start: str | None = None,
    end: str | None = None,
    limit: int = 500,
    offset: int = 0,
) -> list[dict[str, Any]]:
    """
    Events for the org, optionally narrowed to a matter and/or a date window.

    The window is inclusive on both ends and compares against `starts_at`, which
    is what a month/week/day grid actually asks for.
    """
    where, params = _event_filters(matter_uid, start, end)
    params.extend([limit, offset])

    rows = fetch_all(
        f"""
        SELECT {_SELECT}
        FROM workspace_events e
        LEFT JOIN workspace_matters m ON m.id = e.matter_id
        WHERE {where}
        ORDER BY e.starts_at ASC
        LIMIT %s OFFSET %s
        """,
        params,
    )
    return rows_to_jsonable(rows)


def get_event(event_uid: str, verb: str = "view") -> dict[str, Any] | None:
    guard.event_or_404(event_uid, verb)
    ctx = get_current_context()
    row = fetch_one(
        f"""
        SELECT {_SELECT}
        FROM workspace_events e
        LEFT JOIN workspace_matters m ON m.id = e.matter_id
        WHERE e.event_uid::text = %s AND e.organization_id = %s
        """,
        [event_uid, ctx["organization_id"]],
    )
    return to_jsonable(row) if row else None


def create_event(
    title: str,
    starts_at: str,
    *,
    event_type: str = "task",
    status: str = "scheduled",
    ends_at: str | None = None,
    all_day: bool = False,
    matter_uid: str | None = None,
    location: str | None = None,
    assignees: list[str] | None = None,
    notes: str | None = None,
    metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    ctx = get_current_context()
    matter_id = _matter_id(matter_uid)
    rows = execute(
        """
        INSERT INTO workspace_events(
            organization_id, matter_id, created_by_user_id, title, event_type, status,
            starts_at, ends_at, all_day, location, assignees, notes, metadata)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        RETURNING id, event_uid::text
        """,
        [
            ctx["organization_id"],
            matter_id,
            ctx["user_id"],
            title,
            event_type,
            status,
            starts_at,
            ends_at,
            all_day,
            location,
            as_jsonb(assignees or []),
            notes,
            as_jsonb(metadata or {}),
        ],
        returning=True,
    )
    created = rows[0]
    audit_event(
        "event.create",
        "workspace_event",
        created["id"],
        organization_id=int(ctx["organization_id"]),
        user_id=int(ctx["user_id"]),
        metadata={"event_uid": created["event_uid"], "title": title},
    )
    # Re-read so the caller gets the matter join too.
    full = get_event(created["event_uid"]) or to_jsonable(created)
    producers.event_created(full)
    return full


def update_event(event_uid: str, patch: dict[str, Any]) -> dict[str, Any] | None:
    """Update only the fields supplied. `matter_uid` is resolved to `matter_id`.

    Moving an event to another matter (or out of one) needs the right to add a
    calendar entry there as well as the right to edit this one.
    """
    ctx = get_current_context()
    guard.event_or_404(event_uid, "edit")
    columns = {
        "title": patch.get("title"),
        "event_type": patch.get("event_type"),
        "status": patch.get("status"),
        "starts_at": patch.get("starts_at"),
        "ends_at": patch.get("ends_at"),
        "all_day": patch.get("all_day"),
        "location": patch.get("location"),
        "notes": patch.get("notes"),
    }
    sets: list[str] = []
    params: list[Any] = []
    for column, value in columns.items():
        if value is not None:
            sets.append(f"{column} = %s")
            params.append(value)
    if patch.get("assignees") is not None:
        sets.append("assignees = %s")
        params.append(as_jsonb(patch["assignees"]))
    if patch.get("metadata") is not None:
        sets.append("metadata = COALESCE(metadata, '{}'::jsonb) || %s::jsonb")
        params.append(as_jsonb(patch["metadata"]))
    # Passing matter_uid explicitly as null detaches the event from its matter.
    if "matter_uid" in patch:
        sets.append("matter_id = %s")
        params.append(_matter_id(patch["matter_uid"]))

    if not sets:
        return get_event(event_uid)

    params.extend([event_uid, ctx["organization_id"]])
    rows = execute(
        f"""
        UPDATE workspace_events
        SET {", ".join(sets)}, updated_at = NOW()
        WHERE event_uid::text = %s AND organization_id = %s
        RETURNING event_uid::text
        """,
        params,
        returning=True,
    )
    if not rows:
        return None
    return get_event(rows[0]["event_uid"])


def delete_event(event_uid: str) -> bool:
    guard.event_or_404(event_uid, "delete")
    ctx = get_current_context()
    rows = execute(
        """
        DELETE FROM workspace_events
        WHERE event_uid::text = %s AND organization_id = %s
        RETURNING id, title
        """,
        [event_uid, ctx["organization_id"]],
        returning=True,
    )
    if not rows:
        return False
    audit_event(
        "event.delete",
        "workspace_event",
        rows[0]["id"],
        organization_id=int(ctx["organization_id"]),
        user_id=int(ctx["user_id"]),
        metadata={"event_uid": event_uid, "title": rows[0].get("title")},
    )
    return True
