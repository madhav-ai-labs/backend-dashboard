from __future__ import annotations

from typing import Any

from Backend.db import execute, fetch_all, fetch_one, rows_to_jsonable, to_jsonable, as_jsonb
from Backend.notifications import producers
from Backend.auth.context import get_current_context


def _resolve_matter_id(matter_uid: str | None, org_id: int) -> int | None:
    if not matter_uid:
        return None
    row = fetch_one(
        "SELECT id FROM workspace_matters WHERE matter_uid::text = %s AND organization_id = %s",
        [matter_uid, org_id],
    )
    return row["id"] if row else None


def _resolve_session_id(session_uid: str | None, org_id: int) -> int | None:
    if not session_uid:
        return None
    row = fetch_one(
        "SELECT id FROM workspace_sessions WHERE session_uid::text = %s AND organization_id = %s",
        [session_uid, org_id],
    )
    return row["id"] if row else None


def create_artifact(title: str, content: str, artifact_type: str = "draft", matter_uid: str | None = None, session_uid: str | None = None, content_json: dict[str, Any] | None = None, metadata: dict[str, Any] | None = None) -> dict[str, Any]:
    ctx = get_current_context()
    matter_id = _resolve_matter_id(matter_uid, int(ctx["organization_id"]))
    session_id = _resolve_session_id(session_uid, int(ctx["organization_id"]))
    rows = execute(
        """
        INSERT INTO workspace_artifacts(session_id, matter_id, organization_id, created_by_user_id, artifact_type, title, content, content_json, status, metadata)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 'draft', %s)
        RETURNING id, artifact_uid::text, session_id, matter_id, organization_id, artifact_type, title, content, content_json, status, metadata, created_at, updated_at
        """,
        [session_id, matter_id, ctx["organization_id"], ctx["user_id"], artifact_type, title, content, as_jsonb(content_json or {}), as_jsonb(metadata or {})],
        returning=True,
    )
    created = to_jsonable(rows[0])
    producers.artifact_created(created)
    return created


def _artifact_filters(matter_uid: str | None, session_uid: str | None) -> tuple[str, list[Any]]:
    """The WHERE shared by the list and the count, so the two cannot disagree."""
    ctx = get_current_context()
    params: list[Any] = [ctx["organization_id"]]
    where = "a.organization_id = %s"
    if matter_uid:
        where += " AND m.matter_uid = %s"
        params.append(matter_uid)
    if session_uid:
        where += " AND s.session_uid = %s"
        params.append(session_uid)
    return where, params


def count_artifacts(matter_uid: str | None = None, session_uid: str | None = None) -> int:
    """An exact count for a nav badge -- no rows, no limit."""
    where, params = _artifact_filters(matter_uid, session_uid)
    row = fetch_one(
        f"""
        SELECT COUNT(*) AS count
        FROM workspace_artifacts a
        LEFT JOIN workspace_matters m ON m.id = a.matter_id
        LEFT JOIN workspace_sessions s ON s.id = a.session_id
        WHERE {where}
        """,
        params,
    )
    return int(row["count"]) if row else 0


def list_artifacts(matter_uid: str | None = None, session_uid: str | None = None, limit: int = 50, offset: int = 0) -> list[dict[str, Any]]:
    where, params = _artifact_filters(matter_uid, session_uid)
    params.extend([limit, offset])
    rows = fetch_all(
        f"""
        SELECT a.id, a.artifact_uid::text, a.artifact_type, a.title, a.content, a.content_json, a.status, a.metadata, a.created_at, a.updated_at,
               m.matter_uid::text, s.session_uid::text
        FROM workspace_artifacts a
        LEFT JOIN workspace_matters m ON m.id = a.matter_id
        LEFT JOIN workspace_sessions s ON s.id = a.session_id
        WHERE {where}
        ORDER BY a.updated_at DESC NULLS LAST
        LIMIT %s OFFSET %s
        """,
        params,
    )
    return rows_to_jsonable(rows)


def get_artifact(artifact_uid: str) -> dict[str, Any] | None:
    ctx = get_current_context()
    row = fetch_one(
        """
        SELECT id, artifact_uid::text, session_id, matter_id, organization_id, artifact_type, title, content, content_json, status, metadata, created_at, updated_at
        FROM workspace_artifacts
        WHERE artifact_uid = %s AND organization_id = %s
        """,
        [artifact_uid, ctx["organization_id"]],
    )
    return to_jsonable(row) if row else None


def update_artifact_content_json(artifact_uid: str, patch: dict[str, Any]) -> dict[str, Any] | None:
    """Shallow-merge keys into `content_json`, leaving content and history alone.

    Separate from `update_artifact` deliberately. That function snapshots the
    artifact into `metadata.versions` on every call, which is right for an edit
    and wrong for a bookkeeping write -- recording that a lawyer accepted a
    statutory suggestion should not manufacture a document version whose content
    is identical to the previous one.
    """
    current = get_artifact(artifact_uid)
    if not current:
        return None
    merged = {**(current.get("content_json") or {}), **patch}
    rows = execute(
        """
        UPDATE workspace_artifacts
        SET content_json = %s, updated_at = NOW()
        WHERE artifact_uid = %s
        RETURNING id, artifact_uid::text, artifact_type, title, content, content_json, status, metadata, created_at, updated_at
        """,
        [as_jsonb(merged), artifact_uid],
        returning=True,
    )
    return to_jsonable(rows[0]) if rows else None


def update_artifact(artifact_uid: str, *, title: str | None = None, content: str | None = None, status: str | None = None, metadata: dict[str, Any] | None = None) -> dict[str, Any] | None:
    current = get_artifact(artifact_uid)
    if not current:
        return None
    meta = current.get("metadata") or {}
    versions = meta.get("versions") or []
    versions.append({"title": current.get("title"), "content": current.get("content"), "status": current.get("status"), "updated_at": current.get("updated_at")})
    meta.update(metadata or {})
    meta["versions"] = versions[-25:]
    rows = execute(
        """
        UPDATE workspace_artifacts
        SET title = COALESCE(%s, title), content = COALESCE(%s, content), status = COALESCE(%s, status), metadata = %s, updated_at = NOW()
        WHERE artifact_uid = %s
        RETURNING id, artifact_uid::text, artifact_type, title, content, content_json, status, metadata, created_at, updated_at
        """,
        [title, content, status, as_jsonb(meta), artifact_uid],
        returning=True,
    )
    return to_jsonable(rows[0]) if rows else None
