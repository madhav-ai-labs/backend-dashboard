from __future__ import annotations

from typing import Any, Optional
from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from Backend.artifacts.exporters import export_docx, export_markdown
from Backend.artifacts.service import count_artifacts, create_artifact, get_artifact, list_artifacts, update_artifact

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
