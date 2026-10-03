from __future__ import annotations

import time

from fastapi import APIRouter, HTTPException, Query, Request

from Backend.models import SearchRequest
from Backend.search.research_search_service import search as run_search
from Backend.search.search_learning import record_search_event
from Backend.auth.context import get_current_context

router = APIRouter(prefix="/search", tags=["Search"])


def perform_search(request: SearchRequest) -> dict:
    """One corpus search plus its learning event. What the `search.*` operations run."""
    start = time.time()
    ctx = get_current_context()
    payload = run_search(
        request.query,
        request.filters,
        mode=request.mode,
        limit=request.limit,
        offset=request.offset,
        include_paragraphs=request.include_paragraphs,
    )
    record_search_event(
        request.query,
        request.mode,
        organization_id=int(ctx["organization_id"]),
        user_id=int(ctx["user_id"]),
        metadata={"matter_uid": request.matter_uid, "session_uid": request.session_uid},
    )
    payload["latency_ms"] = round((time.time() - start) * 1000, 2)
    return payload


def _submit(operation: str, request: SearchRequest, http_request: Request | None):
    """Corpus search is HEAVY work: it runs as an attached job with a heavy
    database slot and a statement timeout, through the Request Manager."""
    from Backend.orchestration import request_manager as rm

    if not rm.enforced():
        try:
            return perform_search(request)
        except Exception as exc:
            raise HTTPException(status_code=500, detail=str(exc))
    _, outcome = rm.run(operation, request.model_dump(mode="json"),
                        idempotency_key=rm.idempotency_key_from(http_request))
    return outcome.get("result") if outcome.get("result") is not None else outcome


@router.post("")
def search_endpoint(request: SearchRequest, http_request: Request = None):
    return _submit("search.research" if request.mode == "research" else "search.normal", request, http_request)


@router.post("/normal")
def normal_search(request: SearchRequest, http_request: Request = None):
    request.mode = "normal"
    request.include_paragraphs = False if request.include_paragraphs is None else request.include_paragraphs
    return _submit("search.normal", request, http_request)


@router.post("/research")
def research_search(request: SearchRequest, http_request: Request = None):
    request.mode = "research"
    request.include_paragraphs = True
    return _submit("search.research", request, http_request)


@router.get("/suggest")
def suggest(q: str = Query(..., min_length=1), limit: int = Query(10, ge=1, le=25)):
    # Lightweight suggestions from case title, citation, parties, and aliases.
    # Outside the Request Manager (no job, no queue), so it carries its own two
    # guards: the caller must be able to work in their context, and the trigram
    # scan gets a statement timeout instead of a pooled connection indefinitely.
    from Backend.authz import guard
    from Backend.db import fetch_all, rows_to_jsonable, statement_timeout

    guard.require_active_principal()
    try:
        with statement_timeout(3000):
            rows = fetch_all(
                """
                SELECT label, value, type, score FROM (
                  SELECT case_title AS label, case_uid AS value, 'case_title' AS type, similarity(COALESCE(case_title,''), %s)::float AS score
                  FROM legal_cases WHERE case_title ILIKE %s OR case_title %% %s
                  UNION ALL
                  SELECT primary_citation AS label, case_uid AS value, 'citation' AS type, 0.95::float AS score
                  FROM legal_cases WHERE primary_citation ILIKE %s
                  UNION ALL
                  SELECT alias_text AS label, case_uid AS value, 'alias' AS type, confidence::float AS score
                  -- Only reviewed aliases: a pending one is unverified text another
                  -- customer's searches taught the system, and must not surface.
                  FROM case_aliases WHERE alias_text ILIKE %s AND status IN ('approved','auto_approved')
                ) s
                WHERE label IS NOT NULL
                ORDER BY score DESC NULLS LAST
                LIMIT %s
                """,
                [q, f"%{q}%", q, f"%{q}%", f"%{q}%", limit],
            )
        return {"query": q, "suggestions": rows_to_jsonable(rows)}
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc))
