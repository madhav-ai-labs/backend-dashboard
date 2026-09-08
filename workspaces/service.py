from __future__ import annotations

from typing import Any

from Backend.db import execute, fetch_all, fetch_one, rows_to_jsonable, to_jsonable, as_jsonb
from Backend.notifications import producers
from Backend.services.audit import audit_event
from Backend.auth.context import get_current_context


def create_workspace(title: str, description: str | None = None, court_name: str | None = None, case_number: str | None = None, client_name: str | None = None, metadata: dict[str, Any] | None = None) -> dict[str, Any]:
    ctx = get_current_context()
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
    created = to_jsonable(matter)
    producers.matter_created(created)
    return created


def list_workspaces(status: str | None = None, limit: int = 50, offset: int = 0) -> list[dict[str, Any]]:
    ctx = get_current_context()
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


def count_workspaces(status: str | None = None) -> int:
    """
    How many matters this organization has -- exactly.

    The same WHERE as `list_workspaces` with no LIMIT and no row transfer. The
    caller used to count the returned rows, which capped at 100 and shipped every
    matter's whole `metadata` blob to produce one integer.
    """
    ctx = get_current_context()
    params: list[Any] = [ctx["organization_id"]]
    where = "organization_id = %s"
    if status:
        where += " AND status = %s"
        params.append(status)
    row = fetch_one(f"SELECT COUNT(*) AS count FROM workspace_matters WHERE {where}", params)
    return int(row["count"]) if row else 0


def get_workspace(matter_uid: str) -> dict[str, Any] | None:
    ctx = get_current_context()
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
    ctx = get_current_context()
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
    ctx = get_current_context()
    # Calendar events mirrored from this matter's tasks/notes go with it. Their
    # FK is ON DELETE SET NULL like documents and drafts, but those are real work
    # worth keeping detached — a mirrored reminder for a matter that no longer
    # exists is just a phantom entry on the calendar.
    execute(
        """
        DELETE FROM workspace_events
        WHERE organization_id = %s
          AND matter_id = (
              SELECT id FROM workspace_matters
              WHERE matter_uid = %s AND organization_id = %s
          )
        """,
        [ctx["organization_id"], matter_uid, ctx["organization_id"]],
    )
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
    ctx = get_current_context()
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
        # `tasks` and `filings` were missing here, so the frontend had to fetch
        # the whole matter alongside this endpoint just to read them.
        "tasks": metadata.get("tasks", []),
        "filings": metadata.get("filings", []),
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


def get_workspace_detail(matter_uid: str) -> dict[str, Any] | None:
    """
    Everything the Matter Cabin needs, in one round trip.

    Deliberately returns RAW domain data — arrays, counts, timestamps — and not
    the shape the Cabin renders. Chips, badges, labels and colours are the
    frontend's vocabulary; pushing them into the backend is exactly how the
    design language got split and flattened before. `lib/api-mappers` assembles
    the view model from this.
    """
    ws = get_workspace(matter_uid)
    if not ws:
        return None

    ctx = get_current_context()
    org = ctx["organization_id"]
    metadata = ws.get("metadata") or {}
    matter_id = ws["id"]

    # Next upcoming and most recent past event, for the status cards.
    upcoming = fetch_all(
        """
        SELECT event_uid::text, title, event_type, status, starts_at, ends_at, all_day, location
        FROM workspace_events
        WHERE organization_id = %s AND matter_id = %s AND starts_at >= NOW()
        ORDER BY starts_at ASC
        LIMIT 5
        """,
        [org, matter_id],
    )
    past = fetch_all(
        """
        SELECT event_uid::text, title, event_type, status, starts_at
        FROM workspace_events
        WHERE organization_id = %s AND matter_id = %s AND starts_at < NOW()
        ORDER BY starts_at DESC
        LIMIT 5
        """,
        [org, matter_id],
    )

    artifacts = fetch_all(
        """
        SELECT artifact_uid::text, title, artifact_type, status, updated_at
        FROM workspace_artifacts
        WHERE organization_id = %s AND matter_id = %s
        ORDER BY updated_at DESC NULLS LAST
        LIMIT 20
        """,
        [org, matter_id],
    )

    documents = fetch_one(
        """
        SELECT COUNT(*) AS total,
               COUNT(*) FILTER (WHERE document_type IN ('court_order', 'judgment')) AS orders
        FROM workspace_documents
        WHERE organization_id = %s AND matter_id = %s AND is_deleted = false
        """,
        [org, matter_id],
    ) or {"total": 0, "orders": 0}

    team = fetch_all(
        """
        SELECT u.user_uid::text, u.full_name, u.email, om.role
        FROM organization_members om
        JOIN app_users u ON u.id = om.user_id
        WHERE om.organization_id = %s AND om.status = 'active'
        ORDER BY u.full_name NULLS LAST, u.email
        LIMIT 50
        """,
        [org],
    )

    # The AI brief lives in the existing enrichment table. It stays empty until
    # the LLM phase; the panel renders its own empty state meanwhile.
    brief = None
    try:
        brief = fetch_one(
            """
            SELECT content, status, model_name, updated_at
            FROM llm_case_enrichments
            WHERE case_uid = %s AND enrichment_type = 'matter_brief'
            ORDER BY updated_at DESC NULLS LAST
            LIMIT 1
            """,
            [matter_uid],
        )
    except Exception:
        brief = None

    return {
        "matter": to_jsonable(ws),
        "sections": get_workspace_sections(matter_uid),
        # Free-form metadata arrays the Cabin panels read directly.
        "tasks": metadata.get("tasks", []),
        "filings": metadata.get("filings", []),
        "key_facts": metadata.get("key_facts", []),
        "tags": metadata.get("tags", []),
        "shared_with": metadata.get("shared_with", []),
        "events": {
            "upcoming": rows_to_jsonable(upcoming),
            "past": rows_to_jsonable(past),
        },
        "artifacts": rows_to_jsonable(artifacts),
        "documents": to_jsonable(documents),
        "team": rows_to_jsonable(team),
        "brief": to_jsonable(brief) if brief else None,
    }


def list_practice_items(
    section: str,
    *,
    status: str = "all",
    limit: int = 100,
) -> list[dict[str, Any]]:
    """
    One metadata array flattened across every matter, newest matter first.

    Tasks and notes live inside each matter's `metadata`, but the practice-level
    screens (`/workspace/tasks`, `/workspace/notes`) and the Dashboard show them
    across the whole practice. Flattening here keeps that to one query; doing it
    in the browser costs one request per matter and grows with the caseload.

    Each item carries its owning matter, which is not decoration -- the screens
    write edits back through the per-item endpoints, and those are addressed by
    `matter_uid`.

    `status` applies only to sections whose items have a `done` flag (tasks).
    """
    ctx = get_current_context()
    rows = fetch_all(
        """
        SELECT matter_uid::text, title AS matter_title,
               COALESCE(metadata -> %s, '[]'::jsonb) AS items
        FROM workspace_matters
        WHERE organization_id = %s
        ORDER BY updated_at DESC NULLS LAST
        """,
        [section, ctx["organization_id"]],
    )

    out: list[dict[str, Any]] = []
    for row in rows_to_jsonable(rows):
        items = row.get("items")
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, dict):
                continue
            done = item.get("done") is True
            if status == "open" and done:
                continue
            if status == "done" and not done:
                continue
            out.append(
                {
                    **item,
                    "matter_uid": row.get("matter_uid"),
                    "matter_title": row.get("matter_title"),
                }
            )
            if len(out) >= limit:
                return out
    return out


def list_practice_tasks(status: str = "open", limit: int = 100) -> list[dict[str, Any]]:
    """Outstanding tasks across every matter. See `list_practice_items`."""
    return list_practice_items("tasks", status=status, limit=limit)
    return out
