from __future__ import annotations

import secrets
from typing import Any

from Backend.db import execute, fetch_all, fetch_one, rows_to_jsonable, to_jsonable, as_jsonb
from Backend.notifications import producers
from Backend.auth.context import get_current_context

# ---------------------------------------------------------------------------
# Version history
# ---------------------------------------------------------------------------
#
# Every write snapshots the previous state into `metadata.versions`. That list
# used to be a flat "last 25", which does not survive contact with the product:
# the editor autosaves 1.5s after you stop typing, so a couple of minutes of
# ordinary editing evicts every earlier entry -- including the snapshot a refine
# was taken against. "The lawyer can revert" was aspirational.
#
# So retention is split. Autosave snapshots are churn and get the recency cap;
# refine and revert snapshots are RESTORE POINTS and are kept separately, so
# typing can never push one out.

AUTOSAVE_ORIGIN = "autosave"
RESTORE_ORIGINS = frozenset({"refine", "revert"})
AUTOSAVE_KEEP = 25
RESTORE_KEEP = 15


class ArtifactChanged(Exception):
    """The artifact's text is no longer what the caller last read (compare-and-set lost)."""


def new_version_id() -> str:
    return secrets.token_hex(8)


def _retain(versions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Cap the history without losing a restore point to editing churn."""
    restore = [v for v in versions if v.get("origin") in RESTORE_ORIGINS]
    churn = [v for v in versions if v.get("origin") not in RESTORE_ORIGINS]
    kept = churn[-AUTOSAVE_KEEP:] + restore[-RESTORE_KEEP:]
    # `updated_at` ties on fast successive writes, so order by the sequence
    # number rather than the timestamp.
    kept.sort(key=lambda v: v.get("seq") or 0)
    return kept


def _snapshot(current: dict[str, Any], versions: list[dict[str, Any]], *,
              origin: str, version_id: str) -> dict[str, Any]:
    return {
        "version_id": version_id,
        "origin": origin,
        "seq": max((v.get("seq") or 0) for v in versions) + 1 if versions else 1,
        "title": current.get("title"),
        "content": current.get("content"),
        "status": current.get("status"),
        "updated_at": current.get("updated_at"),
    }


def find_version(artifact: dict[str, Any], version_id: str) -> dict[str, Any] | None:
    versions = (artifact.get("metadata") or {}).get("versions") or []
    return next((v for v in versions if v.get("version_id") == version_id), None)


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
    from Backend.drafting.content import ensure_html

    # Same invariant as the update path: `content` is canonical HTML. Generation
    # already normalises, but every other creator goes through here too.
    content = ensure_html(content)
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


def update_artifact(
    artifact_uid: str,
    *,
    title: str | None = None,
    content: str | None = None,
    status: str | None = None,
    metadata: dict[str, Any] | None = None,
    origin: str = AUTOSAVE_ORIGIN,
    version_id: str | None = None,
    expected_content: str | None = None,
) -> dict[str, Any] | None:
    """Write an artifact, snapshotting the state it is replacing.

    `origin` decides whether the snapshot is churn or a restore point — pass
    "refine" or "revert" for an edit the lawyer must be able to undo. The
    caller may supply `version_id` so it can quote the restore point back in its
    own response without re-reading the row.

    `expected_content` makes the write a compare-and-set: it happens only if the
    stored text is still exactly that, else `ArtifactChanged`. A refinement
    passes the text it was computed from, so it can never overwrite an edit the
    lawyer made while it ran.
    """
    current = get_artifact(artifact_uid)
    if not current:
        return None
    if expected_content is not None and (current.get("content") or "") != expected_content:
        raise ArtifactChanged(artifact_uid)
    # The column holds canonical HTML. Normalised here rather than trusted from
    # the caller, so there is no route by which markdown gets back in -- the
    # editor already sends HTML, and this catches anything else.
    if content is not None:
        from Backend.drafting.content import ensure_html

        content = ensure_html(content)
    meta = current.get("metadata") or {}
    versions = list(meta.get("versions") or [])
    versions.append(
        _snapshot(current, versions, origin=origin, version_id=version_id or new_version_id())
    )
    meta.update(metadata or {})
    meta["versions"] = _retain(versions)
    rows = execute(
        """
        UPDATE workspace_artifacts
        SET title = COALESCE(%s, title), content = COALESCE(%s, content), status = COALESCE(%s, status), metadata = %s, updated_at = NOW()
        WHERE artifact_uid = %s AND (%s::text IS NULL OR COALESCE(content, '') = %s)
        RETURNING id, artifact_uid::text, artifact_type, title, content, content_json, status, metadata, created_at, updated_at
        """,
        [title, content, status, as_jsonb(meta), artifact_uid, expected_content, expected_content],
        returning=True,
    )
    if not rows and expected_content is not None:
        raise ArtifactChanged(artifact_uid)
    return to_jsonable(rows[0]) if rows else None


def revert_artifact(artifact_uid: str, version_id: str) -> dict[str, Any] | None:
    """Restore a previous version, keeping the state it replaced.

    The current content is snapshotted first, so a revert is itself undoable —
    a one-way undo would just be a second way to lose work. Both the snapshot
    taken here and the version being restored are restore points, so neither
    can be evicted by subsequent typing.

    Returns None when the artifact does not exist; raises KeyError when the
    version does, so the caller can tell "no such draft" from "no such version".
    """
    current = get_artifact(artifact_uid)
    if not current:
        return None
    version = find_version(current, version_id)
    if not version:
        raise KeyError(version_id)
    return update_artifact(
        artifact_uid,
        title=version.get("title"),
        content=version.get("content"),
        origin="revert",
    )
