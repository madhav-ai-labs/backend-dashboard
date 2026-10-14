from __future__ import annotations

from typing import Any, Optional
from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from starlette.background import BackgroundTask

from Backend.artifacts.exporters import export_docx, export_markdown, remove_export
from Backend.artifacts.service import (
    ArtifactChanged,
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
    # The `content_version` the editor last had from the server. Sent with new
    # content, it makes the save conditional: if the stored text has moved on
    # since (another tab, a colleague, a refinement), the save is refused
    # rather than silently replacing their work. Omitted, the save is
    # unconditional — which is also how "keep mine" is said.
    base_version: Optional[str] = Field(default=None, max_length=80)


def _with_version(art: dict[str, Any]) -> dict[str, Any]:
    """The artifact, with the version of its text an editor saves against."""
    from Backend.drafting.content import content_version

    return {**art, "content_version": content_version(art.get("content") or "")}


def _conflict(current: dict[str, Any]) -> HTTPException:
    from Backend.drafting.content import content_version

    return HTTPException(status_code=409, detail={
        "code": "edit_conflict",
        "message": "This draft was changed somewhere else after you opened it, so your changes were not saved.",
        "current_version": content_version(current.get("content") or ""),
        "updated_at": current.get("updated_at"),
    })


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
    standalone: bool = Query(False, description="Only drafts that belong to no matter (the studio's own list)"),
):
    if standalone and matter_uid:
        raise HTTPException(status_code=422, detail={
            "code": "invalid", "message": "A list cannot be of one matter and of no matter at once."})
    if count_only:
        return {"count": count_artifacts(matter_uid, session_uid, standalone=standalone)}
    return {"results": list_artifacts(matter_uid, session_uid, limit, offset, standalone=standalone)}


@router.get("/{artifact_uid}")
def get(artifact_uid: str):
    art = get_artifact(artifact_uid)
    if not art:
        raise HTTPException(status_code=404, detail="Not found.")
    return _with_version(art)


@router.patch("/{artifact_uid}")
def patch(artifact_uid: str, payload: ArtifactPatch):
    art = None
    if payload.classification is not None:
        try:
            art = set_classification(artifact_uid, payload.classification)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc))
    if any(v is not None for v in (payload.title, payload.content, payload.status)) or payload.metadata:
        expected = None
        if payload.content is not None and payload.base_version:
            from Backend.drafting.content import content_version

            current = get_artifact(artifact_uid, "edit")
            if not current:
                raise HTTPException(status_code=404, detail="Not found.")
            if content_version(current.get("content") or "") != payload.base_version:
                raise _conflict(current)
            # Compared a moment ago; the write itself is conditional on the
            # same text, so a save that lands in between still loses cleanly.
            expected = current.get("content") or ""
        try:
            art = update_artifact(artifact_uid, title=payload.title, content=payload.content, status=payload.status,
                                  metadata=payload.metadata, expected_content=expected)
        except ArtifactChanged:
            raise _conflict(get_artifact(artifact_uid) or {}) from None
    if art is None:
        art = get_artifact(artifact_uid)
    if not art:
        raise HTTPException(status_code=404, detail="Not found.")
    return _with_version(art)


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
