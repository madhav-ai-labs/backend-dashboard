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


#: `workspace_documents.metadata.origin` of a file attached to a Study Mode question.
STUDY_ORIGIN = "study"
#: A private owner no account has: what is private to it is reachable by no one.
NOBODY = 0


def _uuid_or_none(value: str | None) -> str | None:
    if not value:
        return None
    text = str(value).strip()
    return text if 8 <= len(text) <= 64 else None


#: Retention states, worst last. An item is treated as the furthest along of
#: its own state and its matter's: a document inside a matter marked for
#: deletion is marked for deletion too.
_RETENTION_ORDER = ("active", "archived", "marked_for_deletion", "deleted")


def _worst_retention(row: dict) -> str:
    own = row.get("retention_state") or "active"
    parent = row.get("matter_retention_state") or "active"
    return max(own, parent, key=lambda state: _RETENTION_ORDER.index(state)
               if state in _RETENTION_ORDER else len(_RETENTION_ORDER))


def _hold_active(row: dict) -> bool:
    """Is a legal hold in force over this item right now?

    Two sources, both already in the row: the matter's mirrored hold (every
    resolver joins the matter, so it is free) and an item-level hold, which the
    resolvers ask for as one EXISTS against an indexed table. The engine needs
    both — an item-level hold that only the purge path honoured would still
    allow the ordinary delete route to destroy held material.
    """
    if row.get("item_hold"):
        return True
    if not row.get("legal_hold_id"):
        return False
    until = row.get("legal_hold_until")
    if until is None:
        return True
    from Backend.authz import clock

    return until > clock.now()


#: One EXISTS against `legal_hold_items`, indexed by (resource_type, resource_id).
def _item_hold_sql(kind: str, alias: str) -> str:
    return (f"EXISTS (SELECT 1 FROM legal_hold_items i JOIN legal_holds h ON h.id = i.hold_id "
            f"WHERE i.resource_type = '{kind}' AND i.resource_id = {alias}.id AND h.status = 'active' "
            f"AND (h.until IS NULL OR h.until > NOW())) AS item_hold")


# ---------------------------------------------------------------------------
# Matters
# ---------------------------------------------------------------------------

_MATTER_COLS = ("id, matter_uid::text AS uid, organization_id, classification, status, created_by_user_id, "
                "retention_state, legal_hold_id, legal_hold_until, metadata->>'processing' AS processing, "
                "EXISTS (SELECT 1 FROM legal_hold_items i JOIN legal_holds h ON h.id = i.hold_id "
                "WHERE i.resource_type = 'matter' AND i.resource_id = workspace_matters.id "
                "AND h.status = 'active' AND (h.until IS NULL OR h.until > NOW())) AS item_hold")


def _matter_resource(row: dict) -> Resource:
    return Resource(
        type="matter", id=int(row["id"]), uid=row["uid"], org_id=int(row["organization_id"]),
        matter_id=int(row["id"]), feature="matter", classification=row.get("classification") or "internal",
        matter_classification=row.get("classification") or "internal",
        created_by=row.get("created_by_user_id"),
        state={"matter_status": row.get("status"), "retention_state": row.get("retention_state"),
               # A hold is a preservation obligation: it blocks deletion and
               # nothing else, so it rides along rather than hiding the row.
               "legal_hold": _hold_active(row),
               # Where the matter's content may be processed (`llm/governance.route`).
               # Unset means the organisation's policy decides.
               "processing": row.get("processing") or "policy"},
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
              d.uploaded_by_user_id, d.is_deleted, d.retention_state, d.metadata->>'origin' AS origin,
              m.classification AS matter_classification,
              m.status AS matter_status, m.legal_hold_id, m.legal_hold_until,
              m.retention_state AS matter_retention_state, """ + _item_hold_sql("document", "d")
    base = f"SELECT {cols} FROM workspace_documents d LEFT JOIN workspace_matters m ON m.id = d.matter_id"
    if id is not None:
        row = fetch_one(base + " WHERE d.id = %s", [id])
    else:
        uid = _uuid_or_none(uid)
        row = fetch_one(base + " WHERE d.document_uid::text = %s", [uid]) if uid else None
    if not row or (row.get("is_deleted") and not include_deleted):
        return None
    # A file attached to a Study Mode question is its uploader's alone, in
    # whichever workspace it was attached. `NOBODY` stands in for an uploader
    # whose account is gone, so the file never falls back to the firm's rules.
    study = row.get("matter_id") is None and row.get("origin") == STUDY_ORIGIN
    return Resource(
        type="document", id=int(row["id"]), uid=row["uid"], org_id=int(row["organization_id"]),
        matter_id=row.get("matter_id"), feature=row.get("feature") or "documents",
        classification=row.get("classification") or "internal",
        matter_classification=row.get("matter_classification"), created_by=row.get("uploaded_by_user_id"),
        private_owner=(row.get("uploaded_by_user_id") or NOBODY) if study else None,
        state={"deleted": bool(row.get("is_deleted")), "matter_status": row.get("matter_status"),
               "retention_state": _worst_retention(row), "legal_hold": _hold_active(row),
               "study_material": study},
    )


def artifact(uid: str | None = None, *, id: int | None = None) -> Resource | None:
    cols = """a.id, a.artifact_uid::text AS uid, a.organization_id, a.matter_id, a.classification,
              a.created_by_user_id, a.workflow_state, a.status, a.retention_state,
              m.classification AS matter_classification, m.status AS matter_status,
              m.legal_hold_id, m.legal_hold_until, m.retention_state AS matter_retention_state,
              """ + _item_hold_sql("artifact", "a")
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
        state={"workflow_state": row.get("workflow_state"), "matter_status": row.get("matter_status"),
               "retention_state": _worst_retention(row), "legal_hold": _hold_active(row)},
    )


def session(uid: str | None = None, *, id: int | None = None) -> Resource | None:
    cols = """s.id, s.session_uid::text AS uid, s.organization_id, s.matter_id, s.classification, s.user_id,
              s.retention_state, m.classification AS matter_classification, m.status AS matter_status,
              m.legal_hold_id, m.legal_hold_until, m.retention_state AS matter_retention_state,
              """ + _item_hold_sql("session", "s")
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
        state={"matter_status": row.get("matter_status"), "retention_state": _worst_retention(row),
               "legal_hold": _hold_active(row)},
    )


def event(uid: str | None = None) -> Resource | None:
    uid = _uuid_or_none(uid)
    if uid is None:
        return None
    row = fetch_one(
        """
        SELECT e.id, e.event_uid::text AS uid, e.organization_id, e.matter_id, e.classification,
               e.created_by_user_id, e.retention_state, m.classification AS matter_classification,
               m.status AS matter_status, m.legal_hold_id, m.legal_hold_until,
               m.retention_state AS matter_retention_state,
               EXISTS (SELECT 1 FROM legal_hold_items i JOIN legal_holds h ON h.id = i.hold_id
                        WHERE i.resource_type = 'event' AND i.resource_id = e.id AND h.status = 'active'
                          AND (h.until IS NULL OR h.until > NOW())) AS item_hold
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
        state={"matter_status": row.get("matter_status"), "retention_state": _worst_retention(row),
               "legal_hold": _hold_active(row)},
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
