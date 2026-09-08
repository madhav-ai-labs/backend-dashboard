from __future__ import annotations

import time
from fastapi import APIRouter, HTTPException

from Backend.boolean.executor import boolean_search
from Backend.models import BooleanSearchRequest
from Backend.search.search_learning import record_search_event
from Backend.auth.context import get_current_context

router = APIRouter(prefix="/boolean", tags=["Boolean Search"])


@router.post("/search")
def search_boolean(request: BooleanSearchRequest):
    start = time.time()
    try:
        ctx = get_current_context()
        payload = boolean_search(request.query, request.filters, request.limit, request.offset)
        payload["latency_ms"] = round((time.time() - start) * 1000, 2)
        record_search_event(request.query, "boolean", organization_id=int(ctx["organization_id"]), user_id=int(ctx["user_id"]), metadata={"tsquery": payload.get("tsquery")})
        return payload
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))
