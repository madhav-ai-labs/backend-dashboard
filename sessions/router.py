from __future__ import annotations

from typing import Any, Optional
from fastapi import APIRouter, BackgroundTasks, HTTPException, Query
from pydantic import BaseModel, Field

from Backend.sessions.service import add_message, branch_session, count_sessions, create_session, get_messages, get_session, list_sessions
from Backend.sessions.memory_bridge import send_message_to_memory, memory_available

router = APIRouter(prefix="/sessions", tags=["Sessions"])


class SessionCreate(BaseModel):
    title: str
    session_type: str = "research"
    matter_uid: Optional[str] = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class MessageCreate(BaseModel):
    role: str
    content: str
    evidence: list[dict[str, Any]] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)


@router.post("")
def create(payload: SessionCreate):
    return create_session(payload.title, payload.session_type, payload.matter_uid, payload.metadata)


@router.get("")
def list_(
    matter_uid: str | None = None,
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0),
    count_only: bool = Query(False, description="Return only the count, with no rows and no limit"),
):
    if count_only:
        return {"count": count_sessions(matter_uid)}
    return {"results": list_sessions(matter_uid, limit, offset)}


@router.get("/{session_uid}")
def get(session_uid: str):
    session = get_session(session_uid)
    if not session:
        raise HTTPException(status_code=404, detail="Session not found")
    return session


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
