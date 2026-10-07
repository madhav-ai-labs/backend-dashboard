from __future__ import annotations

from typing import Any

from Backend.authz import guard
from Backend.db import execute, fetch_all, fetch_one, rows_to_jsonable, to_jsonable, as_jsonb
from Backend.auth.context import get_current_context
from Backend.sessions.memory_bridge import send_message_to_memory

# A research session belongs to its context. Inside a matter it follows the
# matter's research access; outside one it is its author's own history.


def create_session(title: str, session_type: str = "research", matter_uid: str | None = None, metadata: dict[str, Any] | None = None) -> dict[str, Any]:
    ctx = get_current_context()
    matter = guard.create_in("session", matter_uid, feature="research")
    rows = execute(
        """
        INSERT INTO workspace_sessions(organization_id, matter_id, user_id, title, session_type, status, metadata)
        VALUES (%s, %s, %s, %s, %s, 'active', %s)
        RETURNING id, session_uid::text, organization_id, matter_id, user_id, title, session_type, status, classification, metadata, created_at, updated_at
        """,
        [ctx["organization_id"], matter.id if matter else None, ctx["user_id"], title, session_type,
         as_jsonb(metadata or {})],
        returning=True,
    )
    return to_jsonable(rows[0])


def _session_filters(matter_uid: str | None, session_type: str | None = None) -> tuple[str, list[Any]]:
    """The WHERE shared by the list and the count, so the two cannot disagree."""
    from Backend.retention.service import listed

    scope_sql, params = guard.scope("session", "view", "s")
    where = f"{scope_sql} AND {listed('s')}"
    if matter_uid:
        where += " AND m.matter_uid::text = %s"
        params = [*params, matter_uid]
    if session_type:
        # The column is `session_type`, not "mode": a caller filtering on a name
        # the API does not have got every session back and looked like it had
        # filtered, because an unknown query parameter is dropped in silence.
        where += " AND s.session_type = %s"
        params = [*params, session_type]
    return where, list(params)


def count_sessions(matter_uid: str | None = None, session_type: str | None = None) -> int:
    """An exact count for a nav badge -- no rows, no limit."""
    where, params = _session_filters(matter_uid, session_type)
    row = fetch_one(
        f"""
        SELECT COUNT(*) AS count
        FROM workspace_sessions s
        LEFT JOIN workspace_matters m ON m.id = s.matter_id
        WHERE {where}
        """,
        params,
    )
    return int(row["count"]) if row else 0


def list_sessions(matter_uid: str | None = None, limit: int = 50, offset: int = 0,
                  session_type: str | None = None) -> list[dict[str, Any]]:
    where, params = _session_filters(matter_uid, session_type)
    params.extend([limit, offset])
    rows = fetch_all(
        f"""
        SELECT s.id, s.session_uid::text, s.title, s.session_type, s.status, s.classification, s.metadata,
               s.created_at, s.updated_at, m.matter_uid::text, m.title AS matter_title
        FROM workspace_sessions s
        LEFT JOIN workspace_matters m ON m.id = s.matter_id
        WHERE {where}
        ORDER BY s.updated_at DESC NULLS LAST, s.created_at DESC
        LIMIT %s OFFSET %s
        """,
        params,
    )
    return rows_to_jsonable(rows)


def get_session(session_uid: str, verb: str = "view") -> dict[str, Any] | None:
    """The session, if the caller may `verb` it (otherwise AccessDenied → 404)."""
    guard.session_or_404(session_uid, verb)
    ctx = get_current_context()
    row = fetch_one(
        """
        SELECT s.id, s.session_uid::text, s.organization_id, s.matter_id, s.user_id, s.title, s.session_type,
               s.status, s.classification, s.metadata, s.created_at, s.updated_at,
               m.matter_uid::text, m.title AS matter_title
        FROM workspace_sessions s
        LEFT JOIN workspace_matters m ON m.id = s.matter_id
        WHERE s.session_uid::text = %s AND s.organization_id = %s
        """,
        [session_uid, ctx["organization_id"]],
    )
    return to_jsonable(row) if row else None


def add_message(session_uid: str, role: str, content: str, evidence: list[dict[str, Any]] | None = None, metadata: dict[str, Any] | None = None, *, send_to_memory_now: bool = False) -> dict[str, Any] | None:
    ctx = get_current_context()
    session = get_session(session_uid, "edit")
    if not session:
        return None
    rows = execute(
        """
        INSERT INTO workspace_messages(session_id, organization_id, user_id, role, content, evidence, metadata)
        VALUES (%s, %s, %s, %s, %s, %s, %s)
        RETURNING id, session_id, organization_id, user_id, role, content, evidence, metadata, created_at
        """,
        [session["id"], ctx["organization_id"], ctx["user_id"], role, content, as_jsonb(evidence or []), as_jsonb(metadata or {})],
        returning=True,
    )
    execute("UPDATE workspace_sessions SET updated_at = NOW() WHERE id = %s", [session["id"]])
    msg = to_jsonable(rows[0])
    if send_to_memory_now:
        msg["memory_bridge"] = send_message_to_memory(session_uid, role, content, metadata)
    else:
        msg["memory_bridge"] = {"queued": True, "stored": None}
    return msg


def get_messages(session_uid: str, limit: int = 100, offset: int = 0) -> list[dict[str, Any]]:
    session = get_session(session_uid)
    if not session:
        return []
    rows = fetch_all(
        """
        SELECT id, role, content, evidence, metadata, created_at
        FROM workspace_messages
        WHERE session_id = %s AND organization_id = %s
        ORDER BY created_at ASC, id ASC
        LIMIT %s OFFSET %s
        """,
        [session["id"], session["organization_id"], limit, offset],
    )
    return rows_to_jsonable(rows)


def branch_session(session_uid: str, title: str | None = None) -> dict[str, Any] | None:
    original = get_session(session_uid)
    if not original:
        return None
    meta = original.get("metadata") or {}
    meta = {**meta, "branched_from": session_uid}
    # A branch is a new session where the original lives; creating it there is
    # authorized in its own right.
    return create_session(title or f"Branch of {original['title']}", original.get("session_type") or "research", original.get("matter_uid"), meta)
