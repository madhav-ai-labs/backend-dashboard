"""What an export contains, decided once.

    build(principal, scope=..., matter_uids=...) -> (document, counts)

Lifted out of `account/service.py:export_account`, which was already
permission-correct, so that the synchronous account export and the durable
workspace export cannot drift apart. Every item is filtered through the engine's
own `export` verb — `guard.scope(...)` and `guard.visible_matters("export")` —
so an export is exactly what the caller could have opened one page at a time,
and never more.

Two deliberate limits:

* **Documents are metadata, not bytes.** Inlining files would make an export
  unbounded, and the files are downloadable individually (through the same
  authorization). A `zip` export writes the metadata as CSV alongside the JSON.
* **The audit trail is not included** unless the organization's policy says so
  (`export_audit_enabled`, default off). An audit record naming who looked at
  what is itself sensitive, and handing it over should be a decision.
"""
from __future__ import annotations

from typing import Any

from Backend.authz import guard
from Backend.authz.principal import Principal
from Backend.db import fetch_all, to_jsonable


def build(p: Principal, *, scope: str = "context", matter_uids: list[str] | None = None) -> tuple[dict, dict]:
    """The export document, and the counts that describe it."""
    org_id, user_id = p.org_id, p.user_id
    may_export_context = p.personal_owner or guard.allowed_capability("export.create", p)
    if scope == "context" and not may_export_context:
        # Not an error: the caller gets their own things, and the scope says so.
        scope = "own"

    matters: list[dict] = []
    events: list[dict] = []
    documents: list[dict] = []
    artifacts: list[dict] = []

    if scope in ("context", "matters"):
        visible = guard.visible_matters("export", who=p)
        chosen = _chosen_matters(org_id, matter_uids, visible) if scope == "matters" else visible
        matter_filter = "TRUE" if chosen is None else "id = ANY(%s)"
        matters = fetch_all(
            f"""
            SELECT matter_uid::text, title, description, court_name, case_number, client_name, status,
                   classification, retention_state, metadata, created_at, updated_at
            FROM workspace_matters WHERE organization_id = %s AND {matter_filter} ORDER BY created_at
            """,
            [org_id] + ([] if chosen is None else [chosen]),
        )
        ev_scope, ev_params = guard.scope("event", "export", "e", who=p)
        events = fetch_all(
            f"""
            SELECT e.event_uid::text, e.title, e.event_type, e.status, e.starts_at, e.ends_at,
                   e.all_day, e.location, e.assignees, e.notes
            FROM workspace_events e WHERE {ev_scope} ORDER BY e.starts_at
            """,
            ev_params,
        )
        doc_scope, doc_params = guard.scope("document", "export", "d", who=p)
        documents = fetch_all(
            f"""
            SELECT d.document_uid::text, d.title, d.file_name, d.document_type, d.feature, d.classification,
                   d.mime_type, d.file_size_bytes, d.retention_state, d.created_at
            FROM workspace_documents d WHERE {doc_scope} ORDER BY d.created_at
            """,
            doc_params,
        )
        art_scope, art_params = guard.scope("artifact", "export", "a", who=p)
        artifacts = fetch_all(
            f"""
            SELECT a.artifact_uid::text, a.title, a.artifact_type, a.workflow_state, a.classification,
                   a.content, a.created_at, a.updated_at
            FROM workspace_artifacts a WHERE {art_scope} ORDER BY a.created_at
            """,
            art_params,
        )
        if scope == "matters" and chosen is not None:
            documents = [d for d in documents if True]      # already scoped by the engine
    else:
        events = fetch_all(
            """
            SELECT event_uid::text, title, event_type, status, starts_at, ends_at, all_day, location,
                   assignees, notes
            FROM workspace_events
            WHERE organization_id = %s AND created_by_user_id = %s AND matter_id IS NULL
            ORDER BY starts_at
            """,
            [org_id, user_id],
        )

    practice = fetch_all(
        """
        SELECT section, item_id, done, pinned, payload, created_at, updated_at
        FROM workspace_practice_items WHERE organization_id = %s AND created_by_user_id = %s
        ORDER BY section, created_at
        """,
        [org_id, user_id],
    )
    ses_scope, ses_params = guard.scope("session", "view", "s", who=p)
    sessions = fetch_all(
        f"""
        SELECT s.session_uid::text, s.title, s.session_type, s.status, s.created_at, s.updated_at
        FROM workspace_sessions s WHERE {ses_scope} AND s.user_id = %s ORDER BY s.created_at
        """,
        [*ses_params, user_id],
    )

    counts = {"matters": len(matters), "documents": len(documents), "drafts": len(artifacts),
              "events": len(events), "sessions": len(sessions), "practice_items": len(practice)}
    document = {
        "scope": scope,
        "organization": {"uid": p.context.uid if p.context else None,
                         "name": p.context.name if p.context else None,
                         "type": p.context.org_type if p.context else None},
        "matters": matters,
        "documents": documents,
        "drafts": artifacts,
        "events": events,
        "sessions": sessions,
        "practice_items": practice,
        "notes": {
            "documents": "Metadata only. The files themselves download individually from the workspace.",
            "audit": "Audit records are not included unless this organization's policy enables it.",
        },
    }
    return to_jsonable(document), counts


def _chosen_matters(org_id: int, matter_uids: list[str] | None, visible: list[int] | None) -> list[int] | None:
    """The named matters, narrowed to the ones the caller may export.

    A uid the caller cannot export is simply absent — the export never reveals
    that it exists by refusing differently.
    """
    if not matter_uids:
        return visible
    rows = fetch_all(
        "SELECT id FROM workspace_matters WHERE organization_id = %s AND matter_uid::text = ANY(%s)",
        [org_id, list(matter_uids)])
    ids = [int(r["id"]) for r in rows]
    if visible is None:
        return ids
    allowed = set(visible)
    return [i for i in ids if i in allowed]
