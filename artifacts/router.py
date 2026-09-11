from __future__ import annotations

from typing import Any, Optional
from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from Backend.artifacts.exporters import export_docx, export_markdown
from Backend.artifacts.service import (
    RESTORE_ORIGINS,
    count_artifacts,
    create_artifact,
    get_artifact,
    list_artifacts,
    revert_artifact,
    update_artifact,
)
from Backend.db import fetch_all, rows_to_jsonable

router = APIRouter(prefix="/artifacts", tags=["Artifacts"])


class ArtifactCreate(BaseModel):
    title: str
    content: str = ""
    artifact_type: str = "draft"
    matter_uid: Optional[str] = None
    session_uid: Optional[str] = None
    content_json: dict[str, Any] = Field(default_factory=dict)
    metadata: dict[str, Any] = Field(default_factory=dict)


class ArtifactPatch(BaseModel):
    title: Optional[str] = None
    content: Optional[str] = None
    status: Optional[str] = None
    metadata: dict[str, Any] = Field(default_factory=dict)


@router.post("")
def create(payload: ArtifactCreate):
    return create_artifact(payload.title, payload.content, payload.artifact_type, payload.matter_uid, payload.session_uid, payload.content_json, payload.metadata)


@router.get("")
def list_(
    matter_uid: str | None = None,
    session_uid: str | None = None,
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0),
    count_only: bool = Query(False, description="Return only the count, with no rows and no limit"),
):
    if count_only:
        return {"count": count_artifacts(matter_uid, session_uid)}
    return {"results": list_artifacts(matter_uid, session_uid, limit, offset)}


@router.get("/{artifact_uid}")
def get(artifact_uid: str):
    art = get_artifact(artifact_uid)
    if not art:
        raise HTTPException(status_code=404, detail="Artifact not found")
    return art


@router.patch("/{artifact_uid}")
def patch(artifact_uid: str, payload: ArtifactPatch):
    art = update_artifact(artifact_uid, title=payload.title, content=payload.content, status=payload.status, metadata=payload.metadata)
    if not art:
        raise HTTPException(status_code=404, detail="Artifact not found")
    return art


class ArtifactRevert(BaseModel):
    version_id: str


@router.post("/{artifact_uid}/revert")
def revert(artifact_uid: str, payload: ArtifactRevert):
    """Restore a previous version of a draft.

    The counterpart to a refine: the endpoint returns a `version_id` for the
    state it replaced, and this is what turns that id into a real undo. The
    current content is snapshotted first, so the revert is itself undoable.
    """
    try:
        art = revert_artifact(artifact_uid, payload.version_id)
    except KeyError:
        raise HTTPException(
            status_code=404,
            detail=f"Artifact '{artifact_uid}' has no version '{payload.version_id}'.",
        )
    if not art:
        raise HTTPException(status_code=404, detail="Artifact not found")
    return art


@router.get("/{artifact_uid}/versions")
def versions(artifact_uid: str):
    """The restore points available for a draft, newest first.

    Content is deliberately omitted — this is a picker, and a full history of a
    long pleading is a large response nobody asked for. `POST /revert` reads the
    content server-side.
    """
    art = get_artifact(artifact_uid)
    if not art:
        raise HTTPException(status_code=404, detail="Artifact not found")
    rows = (art.get("metadata") or {}).get("versions") or []
    return {
        "results": [
            {
                "version_id": v.get("version_id"),
                "origin": v.get("origin"),
                "seq": v.get("seq"),
                "title": v.get("title"),
                "updated_at": v.get("updated_at"),
                "restore_point": v.get("origin") in RESTORE_ORIGINS,
            }
            for v in reversed(rows)
            if v.get("version_id")
        ]
    }


@router.get("/{artifact_uid}/collaborators")
def collaborators(artifact_uid: str):
    """The people who can see this draft.

    ⚠️ **There is no per-artifact ACL.** Access follows the owning organization,
    so the honest answer is "every active member of it" — and the response says
    so in `scope` rather than implying a document-level share list the product
    does not have. The frontend renders the avatar stack only when `count > 0`.
    """
    art = get_artifact(artifact_uid)
    if not art:
        raise HTTPException(status_code=404, detail="Artifact not found")
    rows = fetch_all(
        """
        SELECT u.user_uid::text, u.full_name, u.email, om.role
        FROM organization_members om
        JOIN app_users u ON u.id = om.user_id
        WHERE om.organization_id = %s AND om.status = 'active'
        ORDER BY u.full_name NULLS LAST, u.email
        LIMIT 100
        """,
        [art["organization_id"]],
    )
    people = rows_to_jsonable(rows)
    return {"results": people, "count": len(people), "scope": "organization"}


@router.get("/{artifact_uid}/export/{fmt}")
def export(artifact_uid: str, fmt: str):
    art = get_artifact(artifact_uid)
    if not art:
        raise HTTPException(status_code=404, detail="Artifact not found")
    if fmt.lower() == "docx":
        path = export_docx(art.get("title") or "artifact", art.get("content") or "")
    elif fmt.lower() in {"md", "markdown", "txt"}:
        path = export_markdown(art.get("title") or "artifact", art.get("content") or "")
    else:
        raise HTTPException(status_code=400, detail="Supported exports: docx, md")
    return FileResponse(path, filename=path.name)
