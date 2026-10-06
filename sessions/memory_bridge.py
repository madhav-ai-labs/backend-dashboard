from __future__ import annotations

import logging
from typing import Any
import httpx

from Backend.config import get_settings

log = logging.getLogger("madhav.sessions.memory")


def memory_available() -> bool:
    s = get_settings()
    return bool(s.memory_bridge_enabled and s.memory_backend_url)


def send_message_to_memory(session_uid: str, role: str, content: str, metadata: dict[str, Any] | None = None) -> dict[str, Any]:
    s = get_settings()
    if not memory_available():
        return {"enabled": False, "stored": False, "reason": "memory bridge disabled"}
    try:
        with httpx.Client(timeout=5.0) as client:
            resp = client.post(
                f"{s.memory_backend_url.rstrip('/')}/memory/messages",
                json={"session_uid": session_uid, "role": role, "content": content, "metadata": metadata or {}},
            )
            return {"enabled": True, "stored": resp.is_success, "status_code": resp.status_code, "response": resp.json() if resp.content else None}
    except Exception as exc:
        # This value is returned to the client; the transport's own message
        # names the internal address it could not reach.
        log.warning("memory bridge store failed: %s", type(exc).__name__)
        return {"enabled": True, "stored": False, "error": "unavailable"}


def get_memory_context(session_uid: str, query: str | None = None) -> dict[str, Any]:
    s = get_settings()
    if not memory_available():
        return {"enabled": False, "context": None, "reason": "memory bridge disabled"}
    try:
        with httpx.Client(timeout=5.0) as client:
            resp = client.get(f"{s.memory_backend_url.rstrip('/')}/memory/context", params={"session_uid": session_uid, "query": query or ""})
            return {"enabled": True, "status_code": resp.status_code, "context": resp.json() if resp.content else None}
    except Exception as exc:
        log.warning("memory bridge read failed: %s", type(exc).__name__)
        return {"enabled": True, "context": None, "error": "unavailable"}
