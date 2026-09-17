from __future__ import annotations

from typing import Any, Optional
from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from starlette.background import BackgroundTask

from Backend.artifacts.exporters import export_docx, export_markdown, remove_export
from Backend.artifacts.service import (
    RESTORE_ORIGINS,
    count_artifacts,
    create_artifact,
    get_artifact,
    list_artifacts,
    people_with_access,
    revert_artifact,
    set_classification,
    update_artifact,
)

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
    classification: Optional[str] = None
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
        raise HTTPException(status_code=404, detail="Not found.")
    return art


@router.patch("/{artifact_uid}")
def patch(artifact_uid: str, payload: ArtifactPatch):
    art = None
    if payload.classification is not None:
        try:
            art = set_classification(artifact_uid, payload.classification)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc))
    if any(v is not None for v in (payload.title, payload.content, payload.status)) or payload.metadata:
        art = update_artifact(artifact_uid, title=payload.title, content=payload.content, status=payload.status,
                              metadata=payload.metadata)
    if art is None:
        art = get_artifact(artifact_uid)
    if not art:
        raise HTTPException(status_code=404, detail="Not found.")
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
        raise HTTPException(status_code=404, detail="Not found.")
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
        raise HTTPException(status_code=404, detail="Not found.")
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
    """The people who can open this draft.

    Computed by the authorization engine for each member — assignment, team,
    grant, profile — so the list is exactly who has access, not "everyone in
    the organization". `via` says why.
    """
    people = people_with_access(artifact_uid)
    return {"results": people, "count": len(people), "scope": "access"}


@router.get("/{artifact_uid}/export/{fmt}")
def export(artifact_uid: str, fmt: str):
    """Export a draft. `export` is its own permission (and an organization can
    turn exports off); every export is audited. The file is written to a
    private temporary directory and removed once it has been sent."""
    if fmt.lower() not in {"docx", "md", "markdown", "txt"}:
        raise HTTPException(status_code=400, detail="Supported exports: docx, md")
    art = get_artifact(artifact_uid, "export")
    if not art:
        raise HTTPException(status_code=404, detail="Not found.")
    if fmt.lower() == "docx":
        path = export_docx(art.get("title") or "artifact", art.get("content") or "")
    else:
        path = export_markdown(art.get("title") or "artifact", art.get("content") or "")
    return FileResponse(path, filename=path.name, headers={"Cache-Control": "no-store"},
                        background=BackgroundTask(remove_export, path))
