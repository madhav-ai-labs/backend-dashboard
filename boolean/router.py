from __future__ import annotations

import logging
import time
from fastapi import APIRouter, HTTPException, Request

from Backend.boolean.executor import boolean_search
from Backend.models import BooleanSearchRequest
from Backend.search.search_learning import record_search_event
from Backend.auth.context import get_current_context
from Backend.security.errors import report

router = APIRouter(prefix="/boolean", tags=["Boolean Search"])
log = logging.getLogger("madhav.search")


def perform_boolean_search(request: BooleanSearchRequest, on_phase=None) -> dict:
    """One boolean corpus search plus its learning event. What `search.boolean` runs."""
    start = time.time()
    ctx = get_current_context()
    payload = boolean_search(request.query, request.filters, request.limit, request.offset,
                             on_phase=on_phase)
    payload["latency_ms"] = round((time.time() - start) * 1000, 2)
    record_search_event(request.query, "boolean", organization_id=int(ctx["organization_id"]), user_id=int(ctx["user_id"]), metadata={"tsquery": payload.get("tsquery")})
    return payload


@router.post("/search")
def search_boolean(request: BooleanSearchRequest, http_request: Request = None):
    """Boolean search over the corpus. Seconds at most since it uses the corpus's
    indexed vector columns, but still a HEAVY job: a heavy database slot, a
    statement timeout, and admission that refuses before the connection pool is
    exhausted — a term most of the corpus contains ranks most of the corpus."""
    from Backend.orchestration import request_manager as rm

    if not rm.enforced():
        try:
            return perform_boolean_search(request)
        except Exception as exc:
            raise HTTPException(status_code=500, detail=report(log, exc, "boolean search"))
    _, outcome = rm.run("search.boolean", request.model_dump(mode="json"),
                        idempotency_key=rm.idempotency_key_from(http_request))
    return outcome.get("result") if outcome.get("result") is not None else outcome


@router.post("/search/stream")
def search_boolean_stream(request: BooleanSearchRequest, http_request: Request = None):
    """The same boolean search, streamed as a durable job.

    Worth knowing before building a progress bar on it: `boolean_search` is one
    statement, so this reports `parse`, then `searching` for the whole query,
    then `snippets`. A Stop is honoured but cannot interrupt the statement --
    see `boolean/executor.py`.
    """
    from Backend.orchestration import request_manager as rm

    if not rm.enforced():
        return search_boolean(request, http_request)
    handle = rm.submit("search.boolean", request.model_dump(mode="json"),
                       idempotency_key=rm.idempotency_key_from(http_request))
    return rm.sse_response(rm.stream(handle))
