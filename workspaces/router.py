from __future__ import annotations

from typing import Any, Optional
from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from Backend.workspaces.service import add_section_item, create_workspace, delete_workspace, get_workspace, get_workspace_detail, count_workspaces, get_workspace_sections, list_practice_items, list_practice_tasks, list_workspaces, update_workspace_fields, update_workspace_metadata
from Backend.workspaces import practice
from Backend.workspaces.worklist import (
    WorklistError,
    delete_item,
    delete_mirrored_event,
    find_item,
    replace_items,
    upsert_item,
    validate_item,
)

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


class SectionItems(BaseModel):
    """Whole-array replace — for bulk operations like reorder or clear-completed."""

    items: list[Any] = Field(default_factory=list)


@router.post("")
def create(payload: WorkspaceCreate):
    return create_workspace(payload.title, payload.description, payload.court_name, payload.case_number, payload.client_name, payload.metadata)


@router.get("")
def list_(
    status: str | None = None,
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0),
    count_only: bool = Query(False, description="Return only {'count': n}, with no rows and no limit"),
):
    """
    Matters for this organization.

    `count_only` exists because a nav badge needs a number, not rows: the list is
    capped at 100, so counting the rows gave a floor rather than a count, and it
    transferred every matter's whole `metadata` blob to produce one integer.
    """
    if count_only:
        return {"count": count_workspaces(status)}
    return {"results": list_workspaces(status, limit, offset)}


@router.get("/tasks")
def practice_tasks(
    status: str = Query("open", pattern="^(open|done|all)$"),
    limit: int = Query(100, ge=1, le=500),
):
    """
    Outstanding tasks across every matter — what the Dashboard's Tasks panel
    shows. Declared BEFORE `/{matter_uid}` so "tasks" is not matched as a uid.
    """
    return {"results": list_practice_tasks(status, limit)}


@router.get("/notes")
def practice_notes(limit: int = Query(200, ge=1, le=500)):
    """
    Every matter's notes, flattened — the practice-wide Notes screen.

    The mirror of `/tasks`. Without it the screen had to fan out one request per
    matter and merge in the browser, which is fine at one matter and linear in
    the caseload after that. Also declared BEFORE `/{matter_uid}`, or "notes" is
    matched as a matter uid.

    No `status` filter: unlike a task, a note is never done.
    """
    return {"results": list_practice_items("notes", limit=limit)}


# ── The practice's own worklist ────────────────────────────────────────────
#
# Distinct from `/tasks` and `/notes` above, and the distinction is the point.
# Those roll UP across matters: every case's tasks, tagged with the case they
# belong to. These are items that belong to no case at all -- "renew the bar
# council registration" -- and live in their own table.
#
# Declared before `/{matter_uid}`, or "practice" is matched as a matter uid.


@router.get("/practice/{section}")
def practice_worklist(
    section: str,
    status: str = Query("all", pattern="^(open|done|all)$"),
    count_only: bool = Query(False, description="Return only {'count': n}"),
):
    """One section of the practice's own worklist. `section` is tasks | notes."""
    try:
        if count_only:
            return {"count": practice.count_items(section, status=status)}
        return {"items": practice.list_items(section)}
    except WorklistError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.put("/practice/{section}/items/{item_id}")
def upsert_practice_item(section: str, item_id: str, payload: SectionItem):
    """
    Insert or update one practice item.

    Validated by the same `validate_item` the matter items use, so the two stores
    cannot drift into different shapes.
    """
    try:
        item = practice.validate_item(section, payload.item)
        return {"items": practice.upsert_item(section, item_id, item)}
    except WorklistError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.delete("/practice/{section}/items/{item_id}")
def delete_practice_item(section: str, item_id: str):
    """
    Remove one practice item, and the calendar event it mirrored.

    Deleting the event here rather than trusting the client means a failed
    browser request cannot leave a reminder for a task that no longer exists.
    """
    try:
        existing = practice.find_item(section, item_id)
        items = practice.delete_item(section, item_id)
    except WorklistError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    if existing:
        delete_mirrored_event(existing.get("eventUid"))
    return {"items": items}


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


@router.put("/{matter_uid}/sections/{section}")
def replace_section(matter_uid: str, section: str, payload: SectionItems):
    """
    Replace a whole section array.

    For bulk edits only (reordering, clearing completed tasks). Single-item
    changes should use the item routes below, which merge server-side and so
    cannot lose a concurrent edit.
    """
    try:
        items = replace_items(matter_uid, section, payload.items)
    except WorklistError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    if items is None:
        raise HTTPException(status_code=404, detail="Workspace not found")
    return {"items": items}


@router.put("/{matter_uid}/sections/{section}/items/{item_id}")
def upsert_section_item(matter_uid: str, section: str, item_id: str, payload: SectionItem):
    """
    Insert or update one item.

    The merge happens inside a single locked statement, so two clients editing
    different items of the same list keep both changes — the whole-array PATCH
    this replaces would silently drop one.
    """
    try:
        item = validate_item(section, payload.item)
    except WorklistError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    items = upsert_item(matter_uid, section, item_id, item)
    if items is None:
        raise HTTPException(status_code=404, detail="Workspace not found")
    return {"items": items}


@router.delete("/{matter_uid}/sections/{section}/items/{item_id}")
def delete_section_item(matter_uid: str, section: str, item_id: str):
    """
    Remove one item, and the calendar event it mirrored.

    Deleting the event here rather than trusting the client means a failed
    browser request cannot leave a reminder for a task that no longer exists.
    """
    existing = find_item(matter_uid, section, item_id)
    items = delete_item(matter_uid, section, item_id)
    if items is None:
        raise HTTPException(status_code=404, detail="Workspace not found")
    if existing:
        delete_mirrored_event(existing.get("eventUid"))
    return {"items": items}
