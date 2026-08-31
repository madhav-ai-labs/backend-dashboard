from __future__ import annotations

from typing import Any, Optional
from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from Backend.workspaces.service import add_section_item, create_workspace, delete_workspace, get_workspace, get_workspace_detail, get_workspace_sections, list_workspaces, update_workspace_fields, update_workspace_metadata

router = APIRouter(prefix="/workspaces", tags=["Workspaces"])


class WorkspaceCreate(BaseModel):
    title: str
    description: Optional[str] = None
    court_name: Optional[str] = None
    case_number: Optional[str] = None
    client_name: Optional[str] = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class WorkspacePatch(BaseModel):
    """
    Partial update. Every field is optional: `metadata` merges into the existing
    jsonb, while the named columns are set outright. Omitted fields are untouched.
    """
    metadata: Optional[dict[str, Any]] = None
    title: Optional[str] = None
    description: Optional[str] = None
    court_name: Optional[str] = None
    case_number: Optional[str] = None
    client_name: Optional[str] = None
    status: Optional[str] = None


class SectionItem(BaseModel):
    item: dict[str, Any]


@router.post("")
def create(payload: WorkspaceCreate):
    return create_workspace(payload.title, payload.description, payload.court_name, payload.case_number, payload.client_name, payload.metadata)


@router.get("")
def list_(status: str | None = None, limit: int = Query(50, ge=1, le=100), offset: int = Query(0, ge=0)):
    return {"results": list_workspaces(status, limit, offset)}


@router.get("/{matter_uid}")
def get(matter_uid: str):
    ws = get_workspace(matter_uid)
    if not ws:
        raise HTTPException(status_code=404, detail="Workspace not found")
    return ws


@router.patch("/{matter_uid}")
def patch(matter_uid: str, payload: WorkspacePatch):
    ws = get_workspace(matter_uid)
    if not ws:
        raise HTTPException(status_code=404, detail="Workspace not found")

    if payload.metadata is not None:
        ws = update_workspace_metadata(matter_uid, payload.metadata)
    if any(
        v is not None
        for v in (
            payload.title,
            payload.description,
            payload.court_name,
            payload.case_number,
            payload.client_name,
            payload.status,
        )
    ):
        ws = update_workspace_fields(
            matter_uid,
            title=payload.title,
            description=payload.description,
            court_name=payload.court_name,
            case_number=payload.case_number,
            client_name=payload.client_name,
            status=payload.status,
        )
    if not ws:
        raise HTTPException(status_code=404, detail="Workspace not found")
    return ws


@router.delete("/{matter_uid}")
def delete(matter_uid: str):
    """
    Permanently delete a matter.

    Its documents, sessions and artifacts are preserved — those foreign keys are
    ON DELETE SET NULL, so the work survives, detached from any matter.
    """
    if not delete_workspace(matter_uid):
        raise HTTPException(status_code=404, detail="Workspace not found")
    return {"deleted": True, "matter_uid": matter_uid}


@router.get("/{matter_uid}/detail")
def detail(matter_uid: str):
    """Everything the Matter Cabin renders, in one round trip (raw domain data)."""
    payload = get_workspace_detail(matter_uid)
    if not payload:
        raise HTTPException(status_code=404, detail="Workspace not found")
    return payload


@router.get("/{matter_uid}/sections")
def sections(matter_uid: str):
    ws = get_workspace(matter_uid)
    if not ws:
        raise HTTPException(status_code=404, detail="Workspace not found")
    return get_workspace_sections(matter_uid)


@router.post("/{matter_uid}/sections/{section}")
def add_item(matter_uid: str, section: str, payload: SectionItem):
    allowed = {"notes", "timeline", "issues", "evidence_map", "contradictions", "hearing_prep", "saved_cases", "saved_paragraphs"}
    if section not in allowed:
        raise HTTPException(status_code=400, detail=f"Unsupported section: {section}")
    ws = add_section_item(matter_uid, section, payload.item)
    if not ws:
        raise HTTPException(status_code=404, detail="Workspace not found")
    return ws
