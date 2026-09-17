"""Resource resolution: the security facts about a resource, from the database.

A resolver looks a resource up by its public uid **without** an organization
filter, so the engine can tell "belongs to another context" (CONTEXT_MISMATCH)
from "does not exist" — and then the API answers both the same way. Parent
relationships (which matter, which session) are always read from the row,
never taken from the request.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from Backend.authz import registry
from Backend.db import fetch_all, fetch_one


@dataclass(frozen=True)
class Resource:
    type: str
    id: int | None
    uid: str | None
    org_id: int
    matter_id: int | None
    feature: str
    classification: str = "internal"
    matter_classification: str | None = None
    created_by: int | None = None
    # Only this user may reach it, whatever else applies (a personal research
    # session or practice item inside a shared context).
    private_owner: int | None = None
    state: dict[str, Any] = field(default_factory=dict)

    @property
    def virtual(self) -> bool:
        """A place to create something, rather than an existing row."""
        return self.id is None


def _uuid_or_none(value: str | None) -> str | None:
    if not value:
        return None
    text = str(value).strip()
    return text if 8 <= len(text) <= 64 else None


# ---------------------------------------------------------------------------
# Matters
# ---------------------------------------------------------------------------

_MATTER_COLS = "id, matter_uid::text AS uid, organization_id, classification, status, created_by_user_id"


def _matter_resource(row: dict) -> Resource:
    return Resource(
        type="matter", id=int(row["id"]), uid=row["uid"], org_id=int(row["organization_id"]),
        matter_id=int(row["id"]), feature="matter", classification=row.get("classification") or "internal",
        matter_classification=row.get("classification") or "internal",
        created_by=row.get("created_by_user_id"), state={"matter_status": row.get("status")},
    )


def matter(uid: str | None = None, *, id: int | None = None) -> Resource | None:
    if id is not None:
        row = fetch_one(f"SELECT {_MATTER_COLS} FROM workspace_matters WHERE id = %s", [id])
    else:
        uid = _uuid_or_none(uid)
        if uid is None:
            return None
        row = fetch_one(f"SELECT {_MATTER_COLS} FROM workspace_matters WHERE matter_uid::text = %s", [uid])
    return _matter_resource(row) if row else None


def matters_by_id(ids: list[int]) -> dict[int, Resource]:
    if not ids:
        return {}
    rows = fetch_all(f"SELECT {_MATTER_COLS} FROM workspace_matters WHERE id = ANY(%s)", [list(ids)])
    return {int(r["id"]): _matter_resource(r) for r in rows}


# ---------------------------------------------------------------------------
# Resources inside a context
# ---------------------------------------------------------------------------


def document(uid: str | None = None, *, id: int | None = None, include_deleted: bool = False) -> Resource | None:
    cols = """d.id, d.document_uid::text AS uid, d.organization_id, d.matter_id, d.feature, d.classification,
              d.uploaded_by_user_id, d.is_deleted, m.classification AS matter_classification,
              m.status AS matter_status"""
    base = f"SELECT {cols} FROM workspace_documents d LEFT JOIN workspace_matters m ON m.id = d.matter_id"
    if id is not None:
        row = fetch_one(base + " WHERE d.id = %s", [id])
    else:
        uid = _uuid_or_none(uid)
        row = fetch_one(base + " WHERE d.document_uid::text = %s", [uid]) if uid else None
    if not row or (row.get("is_deleted") and not include_deleted):
        return None
    return Resource(
        type="document", id=int(row["id"]), uid=row["uid"], org_id=int(row["organization_id"]),
        matter_id=row.get("matter_id"), feature=row.get("feature") or "documents",
        classification=row.get("classification") or "internal",
        matter_classification=row.get("matter_classification"), created_by=row.get("uploaded_by_user_id"),
        state={"deleted": bool(row.get("is_deleted")), "matter_status": row.get("matter_status")},
    )


def artifact(uid: str | None = None, *, id: int | None = None) -> Resource | None:
    cols = """a.id, a.artifact_uid::text AS uid, a.organization_id, a.matter_id, a.classification,
              a.created_by_user_id, a.workflow_state, a.status, m.classification AS matter_classification,
              m.status AS matter_status"""
    base = f"SELECT {cols} FROM workspace_artifacts a LEFT JOIN workspace_matters m ON m.id = a.matter_id"
    if id is not None:
        row = fetch_one(base + " WHERE a.id = %s", [id])
    else:
        uid = _uuid_or_none(uid)
        row = fetch_one(base + " WHERE a.artifact_uid::text = %s", [uid]) if uid else None
    if not row:
        return None
    return Resource(
        type="artifact", id=int(row["id"]), uid=row["uid"], org_id=int(row["organization_id"]),
        matter_id=row.get("matter_id"), feature="drafting", classification=row.get("classification") or "internal",
        matter_classification=row.get("matter_classification"), created_by=row.get("created_by_user_id"),
        state={"workflow_state": row.get("workflow_state"), "matter_status": row.get("matter_status")},
    )


def session(uid: str | None = None, *, id: int | None = None) -> Resource | None:
    cols = """s.id, s.session_uid::text AS uid, s.organization_id, s.matter_id, s.classification, s.user_id,
              m.classification AS matter_classification, m.status AS matter_status"""
    base = f"SELECT {cols} FROM workspace_sessions s LEFT JOIN workspace_matters m ON m.id = s.matter_id"
    if id is not None:
        row = fetch_one(base + " WHERE s.id = %s", [id])
    else:
        uid = _uuid_or_none(uid)
        row = fetch_one(base + " WHERE s.session_uid::text = %s", [uid]) if uid else None
    if not row:
        return None
    matter_id = row.get("matter_id")
    return Resource(
        type="session", id=int(row["id"]), uid=row["uid"], org_id=int(row["organization_id"]),
        matter_id=matter_id, feature="research", classification=row.get("classification") or "internal",
        matter_classification=row.get("matter_classification"), created_by=row.get("user_id"),
        # A research session that belongs to no matter is its author's own history.
        private_owner=row.get("user_id") if matter_id is None else None,
        state={"matter_status": row.get("matter_status")},
    )


def event(uid: str | None = None) -> Resource | None:
    uid = _uuid_or_none(uid)
    if uid is None:
        return None
    row = fetch_one(
        """
        SELECT e.id, e.event_uid::text AS uid, e.organization_id, e.matter_id, e.classification,
               e.created_by_user_id, m.classification AS matter_classification, m.status AS matter_status
        FROM workspace_events e LEFT JOIN workspace_matters m ON m.id = e.matter_id
        WHERE e.event_uid::text = %s
        """,
        [uid],
    )
    if not row:
        return None
    return Resource(
        type="event", id=int(row["id"]), uid=row["uid"], org_id=int(row["organization_id"]),
        matter_id=row.get("matter_id"), feature="calendar", classification=row.get("classification") or "internal",
        matter_classification=row.get("matter_classification"), created_by=row.get("created_by_user_id"),
        state={"matter_status": row.get("matter_status")},
    )


def section(matter_resource: Resource, name: str) -> Resource:
    """A metadata section of a matter (tasks, notes, timeline, ...)."""
    feature = registry.SECTION_FEATURES.get(name, "matter")
    return Resource(
        type="section", id=matter_resource.id, uid=f"{matter_resource.uid}:{name}",
        org_id=matter_resource.org_id, matter_id=matter_resource.id, feature=feature,
        classification=matter_resource.classification,
        matter_classification=matter_resource.classification, created_by=matter_resource.created_by,
        state=dict(matter_resource.state),
    )


def practice_item(org_id: int, owner_user_id: int, item_id: str | None = None) -> Resource:
    """A practice-wide task or note: its author's own, inside the context."""
    return Resource(type="practice_item", id=None, uid=item_id, org_id=org_id, matter_id=None,
                    feature="tasks", created_by=owner_user_id, private_owner=owner_user_id)


def comment_target(resource_type: str, resource_id: int) -> Resource | None:
    if resource_type == "artifact":
        return artifact(id=resource_id)
    if resource_type == "document":
        return document(id=resource_id)
    return None


# ---------------------------------------------------------------------------
# Virtual resources: "a place to create something"
# ---------------------------------------------------------------------------


def in_context(org_id: int, resource_type: str, *, feature: str | None = None,
               creator: int | None = None) -> Resource:
    return Resource(type=resource_type, id=None, uid=None, org_id=org_id, matter_id=None,
                    feature=feature or registry.RESOURCE_TYPES[resource_type], created_by=creator)


def in_matter(matter_resource: Resource, resource_type: str, *, feature: str | None = None) -> Resource:
    return Resource(type=resource_type, id=None, uid=None, org_id=matter_resource.org_id,
                    matter_id=matter_resource.id, feature=feature or registry.RESOURCE_TYPES[resource_type],
                    classification="client_shareable",
                    matter_classification=matter_resource.classification, state=dict(matter_resource.state))


def by_type(resource_type: str, uid: str) -> Resource | None:
    resolver = {"matter": matter, "document": document, "artifact": artifact, "session": session,
                "event": event}.get(resource_type)
    return resolver(uid) if resolver else None


def by_type_id(resource_type: str, resource_id: int) -> Resource | None:
    resolver = {"matter": matter, "document": document, "artifact": artifact, "session": session}.get(resource_type)
    return resolver(id=resource_id) if resolver else None


_TITLE_TABLES = {"document": "workspace_documents", "artifact": "workspace_artifacts"}


def title_of(resource_type: str, resource_id: int) -> str | None:
    """A resource's title. Callers authorize the resource first."""
    table = _TITLE_TABLES.get(resource_type)
    if table is None:
        return None
    row = fetch_one(f"SELECT title FROM {table} WHERE id = %s", [resource_id])
    return (row or {}).get("title")
