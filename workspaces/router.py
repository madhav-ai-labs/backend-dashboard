from __future__ import annotations

from typing import Any, Optional
from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from Backend.workspaces.service import add_section_item, create_workspace, get_workspace, get_workspace_sections, list_workspaces, update_workspace_metadata

router = APIRouter(prefix="/workspaces", tags=["Workspaces"])


class WorkspaceCreate(BaseModel):
    title: str
    description: Optional[str] = None
    court_name: Optional[str] = None
    case_number: Optional[str] = None
    client_name: Optional[str] = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class WorkspacePatch(BaseModel):
    metadata: dict[str, Any]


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
    ws = update_workspace_metadata(matter_uid, payload.metadata)
    if not ws:
        raise HTTPException(status_code=404, detail="Workspace not found")
    return ws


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
