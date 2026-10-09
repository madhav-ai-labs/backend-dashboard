from __future__ import annotations

import json
from typing import Any, Literal, Optional
from fastapi import APIRouter, BackgroundTasks, HTTPException, Query
from pydantic import BaseModel, Field, field_validator

from Backend.security.models import StrictModel
from Backend.sessions.service import (
    add_message,
    branch_session,
    count_sessions,
    create_session,
    delete_session,
    get_messages,
    get_session,
    list_sessions,
    record_session,
)
from Backend.sessions.memory_bridge import send_message_to_memory, memory_available

router = APIRouter(prefix="/sessions", tags=["Sessions"])

#: Spelled out rather than built from `service.SESSION_TYPES`, so the schema
#: says which there are and an unknown one is refused by name (422).
#: `sessions_check.py` asserts the two agree.
SessionType = Literal["research", "case", "case_analysis", "drafting", "draft", "database", "boolean", "study", "chat"]

#: A history entry describes a piece of work; it does not carry it. Enough for a
#: long query and a couple of ids, not for a document.
MAX_METADATA_CHARS = 4000


class SessionCreate(BaseModel):
    title: str = Field(..., min_length=1, max_length=500)
    session_type: SessionType = "research"
    matter_uid: Optional[str] = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class SessionRecord(StrictModel):
    """One piece of work, for the caller's own history. No matter: see `record_session`."""

    title: str = Field(..., min_length=1, max_length=300)
    session_type: SessionType
    metadata: dict[str, Any] = Field(default_factory=dict)

    @field_validator("title")
    @classmethod
    def _one_line(cls, value: str) -> str:
        value = " ".join(value.split())
        if not value:
            raise ValueError("A title is required.")
        return value

    @field_validator("metadata")
    @classmethod
    def _small(cls, value: dict[str, Any]) -> dict[str, Any]:
        if len(json.dumps(value, default=str)) > MAX_METADATA_CHARS:
            raise ValueError(f"metadata is limited to {MAX_METADATA_CHARS} characters.")
        return value


class MessageCreate(BaseModel):
    role: str
    content: str
    evidence: list[dict[str, Any]] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)


@router.post("")
def create(payload: SessionCreate):
    return create_session(payload.title, payload.session_type, payload.matter_uid, payload.metadata)


@router.post("/record")
def record(payload: SessionRecord):
    """Note a piece of work in the caller's history, idempotently.

    The entry is identified by its kind and its subject — `metadata.case_uid`,
    else `metadata.artifact_uid`, else `metadata.query`, else the title. The
    first record makes it; a later one for the same subject updates its title,
    moves it to the top (`updated_at`) and returns the same `session_uid`. So a
    client never needs to read before it writes, and sending a record twice is
    harmless. `recorded` says which happened: `created` or `updated`.
    """
    return record_session(payload.title, payload.session_type, payload.metadata)


@router.get("")
def list_(
    matter_uid: str | None = None,
    session_type: str | None = Query(None, description="research | chat | ... — the stored session_type"),
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0),
    count_only: bool = Query(False, description="Return only the count, with no rows and no limit"),
):
    """
    Sessions the caller may read, newest first.

    `session_type` is the filter the Research history screen needs, and it is
    named after the column it filters. There is deliberately no `mode` alias:
    FastAPI drops an unknown query parameter without complaint, so a caller
    asking for `?mode=research` received every session type and could not tell.

    Beside the rows: `total`, how many match in all (the same count
    `count_only` returns), and `has_more`, whether any lie beyond this page — so
    a full page need not be shown as "100+".
    """
    if count_only:
        return {"count": count_sessions(matter_uid, session_type)}
    rows = list_sessions(matter_uid, limit, offset, session_type)
    total = count_sessions(matter_uid, session_type)
    return {"results": rows, "total": total, "has_more": offset + len(rows) < total}


@router.get("/{session_uid}")
def get(session_uid: str):
    session = get_session(session_uid)
    if not session:
        raise HTTPException(status_code=404, detail="Session not found")
    return session


@router.delete("/{session_uid}")
def delete(session_uid: str):
    """Remove a session from history.

    Hidden from every list at once, restorable until `purge_after`
    (Settings → Data retention), then removed with its messages and whatever it
    recorded. Refused under a legal hold (409). A second delete finds the first
    and changes nothing.
    """
    scheduled = delete_session(session_uid)
    return {"deleted": True, "session_uid": session_uid, "scheduled": True,
            "purge_after": scheduled["purge_after"], "request_uid": scheduled["request_uid"],
            "note": scheduled["note"]}


@router.post("/{session_uid}/messages")
def add_msg(session_uid: str, payload: MessageCreate, background_tasks: BackgroundTasks):
    msg = add_message(session_uid, payload.role, payload.content, payload.evidence, payload.metadata)
    if msg and memory_available():
        background_tasks.add_task(send_message_to_memory, session_uid, payload.role, payload.content, payload.metadata)
    if not msg:
        raise HTTPException(status_code=404, detail="Session not found")
    return msg


@router.get("/{session_uid}/messages")
def messages(session_uid: str, limit: int = Query(100, ge=1, le=500), offset: int = Query(0, ge=0)):
    session = get_session(session_uid)
    if not session:
        raise HTTPException(status_code=404, detail="Session not found")
    return {"session_uid": session_uid, "messages": get_messages(session_uid, limit, offset)}


@router.post("/{session_uid}/branch")
def branch(session_uid: str, title: str | None = None):
    new_session = branch_session(session_uid, title)
    if not new_session:
        raise HTTPException(status_code=404, detail="Session not found")
    return new_session
