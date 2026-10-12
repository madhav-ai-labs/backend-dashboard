from __future__ import annotations

from typing import Any, Optional
from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from Backend.authz import guard, registry, resources as res
from Backend.workspaces.service import LIST_INCLUDES, add_section_item, create_workspace, delete_workspace, get_workspace_detail, count_workspaces, get_workspace_sections, list_practice_items, list_practice_tasks, list_workspaces, readable_workspace, update_workspace_fields, update_workspace_metadata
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

#: Matter statuses that take it out of active work.
_ARCHIVE_STATUSES = frozenset({"archived", "closed"})


class WorkspaceCreate(BaseModel):
    title: str
    description: Optional[str] = None
    court_name: Optional[str] = None
    case_number: Optional[str] = None
    client_name: Optional[str] = None
    classification: Optional[str] = None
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
    classification: Optional[str] = None


class SectionItem(BaseModel):
    item: dict[str, Any]


class SectionItems(BaseModel):
    """Whole-array replace — for bulk operations like reorder or clear-completed."""

    items: list[Any] = Field(default_factory=list)


def _matter(matter_uid: str, verb: str = "view") -> res.Resource:
    return guard.matter_or_404(matter_uid, verb)


def _not_reserved(*keys: str) -> None:
    """Some metadata keys are settings with their own route and their own
    permission. `processing` decides where a matter's content may be sent; an
    editor patching the matter must not be able to change it on the way."""
    from Backend.casespace.policy import reserved

    taken = reserved(keys)
    if taken:
        raise HTTPException(status_code=422, detail={
            "code": "reserved_key",
            "message": f"'{taken[0]}' is not set here. Use /casespace/{{matter_uid}}/{taken[0]}.",
        })


def _section(matter_uid: str, section: str, verb: str) -> res.Resource:
    """A section of a matter the caller may `verb`. Sections are governed by
    their own feature (tasks, notes, timeline, evidence, ...)."""
    matter = _matter(matter_uid)
    return guard.require(f"section.{verb}", res.section(matter, section))


@router.post("")
def create(payload: WorkspaceCreate):
    _not_reserved(*payload.metadata)
    try:
        return create_workspace(payload.title, payload.description, payload.court_name, payload.case_number,
                                payload.client_name, payload.metadata, payload.classification)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))


@router.get("")
def list_(
    status: str | None = None,
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0),
    count_only: bool = Query(False, description="Return only {'count': n}, with no rows and no limit"),
    include: str | None = Query(None, description="Comma-separated extras: document_count"),
):
    """
    Matters the caller may open in this context.

    `count_only` exists because a nav badge needs a number, not rows: the list is
    capped at 100, so counting the rows gave a floor rather than a count, and it
    transferred every matter's whole `metadata` blob to produce one integer.

    `include=document_count` adds each matter's readable document count, so a
    dashboard showing six matters makes one request instead of seven. It is
    opt-in: an unknown name is ignored, and a caller that does not ask pays
    nothing.
    """
    if count_only:
        return {"count": count_workspaces(status)}
    asked = [name.strip() for name in (include or "").split(",")]
    extras = tuple(name for name in asked if name in LIST_INCLUDES)
    return {"results": list_workspaces(status, limit, offset, extras)}


@router.get("/tasks")
def practice_tasks(
    status: str = Query("open", pattern="^(open|done|all)$"),
    limit: int = Query(100, ge=1, le=500),
):
    """
    Outstanding tasks across every matter the caller can read — what the
    Dashboard's Tasks panel shows. Declared BEFORE `/{matter_uid}` so "tasks"
    is not matched as a uid.
    """
    return {"results": list_practice_tasks(status, limit)}


@router.get("/notes")
def practice_notes(limit: int = Query(200, ge=1, le=500)):
    """
    Notes from every matter the caller can read, flattened — the practice-wide
    Notes screen. Also declared BEFORE `/{matter_uid}`.

    No `status` filter: unlike a task, a note is never done.
    """
    return {"results": list_practice_items("notes", limit=limit)}


# ── The caller's own practice worklist ────────────────────────────────────
#
# Distinct from `/tasks` and `/notes` above, and the distinction is the point.
# Those roll UP across matters. These are items that belong to no case at all
# -- "renew the bar council registration" -- and to their author alone.
#
# Declared before `/{matter_uid}`, or "practice" is matched as a matter uid.


@router.get("/practice/{section}")
def practice_worklist(
    section: str,
    status: str = Query("all", pattern="^(open|done|all)$"),
    count_only: bool = Query(False, description="Return only {'count': n}"),
):
    """One section of the caller's own worklist. `section` is tasks | notes."""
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
    _matter(matter_uid)
    ws = readable_workspace(matter_uid)
    if not ws:
        raise HTTPException(status_code=404, detail="Not found.")
    return ws


@router.patch("/{matter_uid}")
def patch(matter_uid: str, payload: WorkspacePatch):
    matter = _matter(matter_uid)
    # Every part of the patch is authorized for what it touches.
    if payload.metadata is not None:
        _not_reserved(*payload.metadata)
        for section in payload.metadata:
            guard.require("section.edit", res.section(matter, section), not_found=False)
    if any(v is not None for v in (payload.title, payload.description, payload.court_name,
                                   payload.case_number, payload.client_name)):
        guard.require("matter.edit", matter, not_found=False)
    if payload.status is not None:
        verb = "archive" if payload.status in _ARCHIVE_STATUSES else (
            "restore" if matter.state.get("matter_status") in _ARCHIVE_STATUSES else "edit")
        guard.require(f"matter.{verb}", matter, not_found=False)
    if payload.classification is not None:
        if payload.classification not in registry.CLASSIFICATIONS:
            raise HTTPException(status_code=422, detail="Unknown classification.")
        guard.require("matter.classify", matter, not_found=False)
        p = guard.principal()
        if not p.personal_owner and not registry.at_most(payload.classification,
                                                         p.snapshot.rules.get("clearance")):
            raise HTTPException(status_code=422, detail="You can't classify a matter above your own clearance.")

    ws = None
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
            payload.classification,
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
            classification=payload.classification,
        )
    if ws is None:
        ws = readable_workspace(matter_uid)
    if not ws:
        raise HTTPException(status_code=404, detail="Not found.")
    return readable_workspace(matter_uid)


@router.delete("/{matter_uid}")
def delete(matter_uid: str):
    """
    Delete a matter and everything in it.

    Hidden at once, restorable until `purge_after` (Settings → Data retention),
    then removed with every copy derived from it. Refused under a legal hold.
    """
    _matter(matter_uid)
    scheduled = delete_workspace(matter_uid)
    # `deleted` is what callers already read; the rest says what "deleted" means.
    return {"deleted": True, "matter_uid": matter_uid, "scheduled": True,
            "purge_after": scheduled["purge_after"], "items": scheduled["items"], "held": scheduled["held"],
            "request_uid": scheduled["request_uid"], "note": scheduled["note"]}


@router.get("/{matter_uid}/detail")
def detail(matter_uid: str):
    """Everything the Matter Cabin renders that the caller may see, in one round trip."""
    payload = get_workspace_detail(matter_uid)
    if not payload:
        raise HTTPException(status_code=404, detail="Not found.")
    return payload


@router.get("/{matter_uid}/sections")
def sections(matter_uid: str):
    _matter(matter_uid)
    return get_workspace_sections(matter_uid)


@router.post("/{matter_uid}/sections/{section}")
def add_item(matter_uid: str, section: str, payload: SectionItem):
    allowed = {"notes", "timeline", "issues", "evidence_map", "contradictions", "hearing_prep", "saved_cases", "saved_paragraphs"}
    if section not in allowed:
        raise HTTPException(status_code=400, detail=f"Unsupported section: {section}")
    _section(matter_uid, section, "edit")
    ws = add_section_item(matter_uid, section, payload.item)
    if not ws:
        raise HTTPException(status_code=404, detail="Not found.")
    return readable_workspace(matter_uid)


@router.put("/{matter_uid}/sections/{section}")
def replace_section(matter_uid: str, section: str, payload: SectionItems):
    """
    Replace a whole section array.

    For bulk edits only (reordering, clearing completed tasks). Single-item
    changes should use the item routes below, which merge server-side and so
    cannot lose a concurrent edit.
    """
    _not_reserved(section)
    _section(matter_uid, section, "edit")
    try:
        items = replace_items(matter_uid, section, payload.items)
    except WorklistError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    if items is None:
        raise HTTPException(status_code=404, detail="Not found.")
    return {"items": items}


@router.put("/{matter_uid}/sections/{section}/items/{item_id}")
def upsert_section_item(matter_uid: str, section: str, item_id: str, payload: SectionItem):
    """
    Insert or update one item.

    The merge happens inside a single locked statement, so two clients editing
    different items of the same list keep both changes — the whole-array PATCH
    this replaces would silently drop one.
    """
    _not_reserved(section)
    _section(matter_uid, section, "edit")
    try:
        item = validate_item(section, payload.item)
    except WorklistError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    items = upsert_item(matter_uid, section, item_id, item)
    if items is None:
        raise HTTPException(status_code=404, detail="Not found.")
    return {"items": items}


@router.delete("/{matter_uid}/sections/{section}/items/{item_id}")
def delete_section_item(matter_uid: str, section: str, item_id: str):
    """
    Remove one item, and the calendar event it mirrored.

    Deleting the event here rather than trusting the client means a failed
    browser request cannot leave a reminder for a task that no longer exists.
    """
    _not_reserved(section)
    _section(matter_uid, section, "edit")
    existing = find_item(matter_uid, section, item_id)
    items = delete_item(matter_uid, section, item_id)
    if items is None:
        raise HTTPException(status_code=404, detail="Not found.")
    if existing:
        delete_mirrored_event(existing.get("eventUid"), matter_uid=matter_uid)
    return {"items": items}
