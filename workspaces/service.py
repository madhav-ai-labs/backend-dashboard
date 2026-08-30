from __future__ import annotations

from typing import Any

from Backend.db import execute, fetch_all, fetch_one, rows_to_jsonable, to_jsonable, as_jsonb
from Backend.services.audit import audit_event
from Backend.services.dev_context import get_dev_context


def create_workspace(title: str, description: str | None = None, court_name: str | None = None, case_number: str | None = None, client_name: str | None = None, metadata: dict[str, Any] | None = None) -> dict[str, Any]:
    ctx = get_dev_context()
    rows = execute(
        """
        INSERT INTO workspace_matters(organization_id, created_by_user_id, title, description, court_name, case_number, client_name, metadata)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
        RETURNING id, matter_uid::text, organization_id, created_by_user_id, title, description, court_name, case_number, client_name, status, metadata, created_at, updated_at
        """,
        [ctx["organization_id"], ctx["user_id"], title, description, court_name, case_number, client_name, as_jsonb(metadata or {})],
        returning=True,
    )
    matter = rows[0]
    audit_event("workspace.create", "workspace_matter", matter["id"], organization_id=int(ctx["organization_id"]), user_id=int(ctx["user_id"]), metadata={"matter_uid": matter["matter_uid"]})
    return to_jsonable(matter)


def list_workspaces(status: str | None = None, limit: int = 50, offset: int = 0) -> list[dict[str, Any]]:
    ctx = get_dev_context()
    params: list[Any] = [ctx["organization_id"]]
    where = "organization_id = %s"
    if status:
        where += " AND status = %s"
        params.append(status)
    params.extend([limit, offset])
    rows = fetch_all(
        f"""
        SELECT id, matter_uid::text, title, description, court_name, case_number, client_name, status, metadata, created_at, updated_at
        FROM workspace_matters
        WHERE {where}
        ORDER BY updated_at DESC NULLS LAST, created_at DESC
        LIMIT %s OFFSET %s
        """,
        params,
    )
    return rows_to_jsonable(rows)


def get_workspace(matter_uid: str) -> dict[str, Any] | None:
    ctx = get_dev_context()
    row = fetch_one(
        """
        SELECT id, matter_uid::text, organization_id, created_by_user_id, title, description, court_name, case_number, client_name, status, metadata, created_at, updated_at
        FROM workspace_matters
        WHERE matter_uid = %s AND organization_id = %s
        """,
        [matter_uid, ctx["organization_id"]],
    )
    return to_jsonable(row) if row else None


def update_workspace_fields(
    matter_uid: str,
    *,
    title: str | None = None,
    description: str | None = None,
    court_name: str | None = None,
    case_number: str | None = None,
    client_name: str | None = None,
    status: str | None = None,
) -> dict[str, Any] | None:
    """Update a matter's own columns. Only the fields supplied are touched."""
    ctx = get_dev_context()
    sets: list[str] = []
    params: list[Any] = []
    for column, value in (
        ("title", title),
        ("description", description),
        ("court_name", court_name),
        ("case_number", case_number),
        ("client_name", client_name),
        ("status", status),
    ):
        if value is not None:
            sets.append(f"{column} = %s")
            params.append(value)
    if not sets:
        return get_workspace(matter_uid)

    params.extend([matter_uid, ctx["organization_id"]])
    rows = execute(
        f"""
        UPDATE workspace_matters
        SET {", ".join(sets)}, updated_at = NOW()
        WHERE matter_uid = %s AND organization_id = %s
        RETURNING id, matter_uid::text, title, description, court_name, case_number, client_name, status, metadata, created_at, updated_at
        """,
        params,
        returning=True,
    )
    if not rows:
        return None
    audit_event(
        "workspace.update",
        "workspace_matter",
        rows[0]["id"],
        organization_id=int(ctx["organization_id"]),
        user_id=int(ctx["user_id"]),
        metadata={"matter_uid": matter_uid, "fields": [s.split(" =")[0] for s in sets]},
    )
    return to_jsonable(rows[0])


def delete_workspace(matter_uid: str) -> bool:
    """
    Permanently remove a matter.

    Documents, sessions and artifacts that referenced it are NOT deleted: their
    foreign keys are ON DELETE SET NULL, so they survive detached from any
    matter. Callers should say so before asking the user to confirm.
    """
    ctx = get_dev_context()
    rows = execute(
        """
        DELETE FROM workspace_matters
        WHERE matter_uid = %s AND organization_id = %s
        RETURNING id, matter_uid::text, title
        """,
        [matter_uid, ctx["organization_id"]],
        returning=True,
    )
    if not rows:
        return False
    audit_event(
        "workspace.delete",
        "workspace_matter",
        rows[0]["id"],
        organization_id=int(ctx["organization_id"]),
        user_id=int(ctx["user_id"]),
        metadata={"matter_uid": matter_uid, "title": rows[0].get("title")},
    )
    return True


def update_workspace_metadata(matter_uid: str, patch: dict[str, Any]) -> dict[str, Any] | None:
    ctx = get_dev_context()
    rows = execute(
        """
        UPDATE workspace_matters
        SET metadata = COALESCE(metadata, '{}'::jsonb) || %s::jsonb,
            updated_at = NOW()
        WHERE matter_uid = %s AND organization_id = %s
        RETURNING id, matter_uid::text, title, description, court_name, case_number, client_name, status, metadata, created_at, updated_at
        """,
        [as_jsonb(patch), matter_uid, ctx["organization_id"]],
        returning=True,
    )
    return to_jsonable(rows[0]) if rows else None


def get_workspace_sections(matter_uid: str) -> dict[str, Any]:
    ws = get_workspace(matter_uid)
    if not ws:
        return {}
    metadata = ws.get("metadata") or {}
    return {
        "notes": metadata.get("notes", []),
        "timeline": metadata.get("timeline", []),
        "issues": metadata.get("issues", []),
        "evidence_map": metadata.get("evidence_map", []),
        "contradictions": metadata.get("contradictions", []),
        "hearing_prep": metadata.get("hearing_prep", []),
        "verification_report": metadata.get("verification_report", {}),
        "saved_cases": metadata.get("saved_cases", []),
        "saved_paragraphs": metadata.get("saved_paragraphs", []),
    }


def add_section_item(matter_uid: str, section: str, item: dict[str, Any]) -> dict[str, Any] | None:
    ws = get_workspace(matter_uid)
    if not ws:
        return None
    metadata = ws.get("metadata") or {}
    current = metadata.get(section)
    if not isinstance(current, list):
        current = []
    current.append(item)
    metadata[section] = current
    return update_workspace_metadata(matter_uid, metadata)
