from __future__ import annotations

import logging
import re
from typing import Any

from Backend.cases.service import get_case_paragraphs
from Backend.db import fetch_all
from Backend.search.research_search_service import search as run_search
from Backend.search.semantic_retrieval import search_semantic_chunks

"""
CHANGES vs original:
- `_load_case_context()` was previously called once PER evidence row inside the
  main loop, meaning a request with `limit=12` could fire up to 12 separate
  sequential DB round-trips just to attach case metadata (an N+1 query
  problem). This version fetches all needed case contexts in a single batched
  query up front (`_load_case_contexts_bulk`) and looks them up from an
  in-memory dict while building evidence. Same output shape, same fallback
  behavior — just one query instead of N.
"""

log = logging.getLogger("madhav.rag")

CASE_UID_PATTERN = re.compile(r"\bcase\s+([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\b", re.I)

_CASE_CONTEXT_COLUMNS = """
    c.case_uid,
    c.case_title,
    c.court_name,
    c.court_code,
    c.judgment_year,
    c.primary_citation,
    c.neutral_citation,
    c.petitioner,
    c.respondent,
    c.summary,
    c.acts,
    c.sections,
    c.subjects,
    c.judges
"""


def build_context_pack(
    query: str,
    *,
    filters=None,
    limit: int = 12,
    include_semantic: bool = True,
    selected_case_uid: str | None = None,
) -> dict[str, Any]:
    """Build a richer evidence context pack for LLM generation.

    The pack combines traditional search evidence with case metadata and optional
    semantic chunk retrieval so the LLM receives a more complete research context.
    """
    # Case Intelligence is not a broad research query: it is an analysis of
    # one case the user explicitly opened.  Resolve that case first and never
    # fall back to passages from another case, even if the broad search finds
    # superficially similar material.
    if selected_case_uid:
        return _build_selected_case_context(query, selected_case_uid, limit)

    try:
        payload = run_search(query, filters, mode="research", limit=limit, include_paragraphs=True)
    except Exception as exc:
        from Backend.security.errors import report

        report(log, exc, "evidence search")
        payload = {
            "query": query,
            "mode": "research",
            "total_returned": 0,
            "results": [],
            "diagnostics": {"search_error": "failed"},
        }

    results = payload.get("results", [])

    # Batch-load case context for every distinct case_uid up front (single query)
    # instead of once per evidence row.
    case_uids = {row.get("case_uid") for row in results if row.get("case_uid")}
    case_context_by_uid = _load_case_contexts_bulk(case_uids)

    evidence: list[dict[str, Any]] = []
    for i, row in enumerate(results, start=1):
        if not (row.get("snippet") or row.get("paragraph_id")):
            continue

        case_uid = row.get("case_uid")
        case_context = case_context_by_uid.get(case_uid, {}) if case_uid else {}
        evidence.append(
            {
                "evidence_id": f"E{i}",
                "case_uid": case_uid,
                "case_title": row.get("case_title") or case_context.get("case_title"),
                "court_name": row.get("court_name") or case_context.get("court_name"),
                "judgment_year": row.get("judgment_year") or case_context.get("judgment_year"),
                "citation": row.get("primary_citation") or row.get("neutral_citation") or case_context.get("primary_citation"),
                "paragraph_id": row.get("paragraph_id"),
                "paragraph_number": row.get("paragraph_number"),
                "page_number": row.get("page_number"),
                "text": row.get("snippet") or row.get("para_text"),
                "score": row.get("score"),
                "match_type": row.get("match_type"),
                "context": case_context,
            }
        )

    semantic_chunks: list[dict[str, Any]] = []
    if include_semantic:
        try:
            semantic_chunks = search_semantic_chunks(query, limit=max(3, min(8, limit)))
        except Exception:
            semantic_chunks = []

    # Semantic retrieval can find relevant source passages even when the
    # keyword/metadata search returns no case row.  Those chunks were
    # previously returned to the client but never promoted to `evidence`,
    # causing the RAG guardrail to reject an otherwise answerable query.
    if not evidence and semantic_chunks:
        evidence = [
            {
                "evidence_id": f"S{i}",
                "case_uid": chunk.get("case_uid") or chunk.get("source_case_uid"),
                "case_title": chunk.get("case_title") or "Semantic source passage",
                "court_name": chunk.get("court_name"),
                "judgment_year": chunk.get("judgment_year"),
                "citation": chunk.get("citation"),
                "paragraph_id": chunk.get("paragraph_id") or chunk.get("chunk_id"),
                "paragraph_number": chunk.get("paragraph_number"),
                "page_number": chunk.get("page_number"),
                "text": chunk.get("text") or chunk.get("content") or "",
                "score": chunk.get("similarity") or chunk.get("score"),
                "match_type": "semantic_chunk",
                "context": {"source": chunk.get("source") or "semantic_chunk"},
            }
            for i, chunk in enumerate(semantic_chunks[:limit], start=1)
            if chunk.get("text") or chunk.get("content")
        ]

    # If search returned a case hit but no paragraph evidence, load paragraphs
    # directly for the resolved case_uid so the RAG layer still has source text.
    if not evidence:
        case_row = next((row for row in results if row.get("case_uid")), None)
        if case_row:
            case_uid = case_row["case_uid"]
            case_context = case_context_by_uid.get(case_uid) or _load_case_context(case_uid)
            try:
                paragraphs = get_case_paragraphs(case_uid, limit=max(8, limit))
                evidence = [
                    {
                        "evidence_id": f"E{i}",
                        "case_uid": case_uid,
                        "case_title": case_row.get("case_title") or case_context.get("case_title"),
                        "court_name": case_row.get("court_name") or case_context.get("court_name"),
                        "judgment_year": case_row.get("judgment_year") or case_context.get("judgment_year"),
                        "citation": case_row.get("primary_citation") or case_row.get("neutral_citation") or case_context.get("primary_citation"),
                        "paragraph_id": p.get("paragraph_uid") or p.get("paragraph_id"),
                        "paragraph_number": p.get("paragraph_number"),
                        "page_number": p.get("page_number"),
                        "text": p.get("clean_text") or p.get("para_text"),
                        "score": None,
                        "match_type": "case_paragraph_fallback",
                        "context": case_context,
                    }
                    for i, p in enumerate(paragraphs, start=1)
                ]
            except Exception:
                evidence = []

    # If the query explicitly mentions a case UID and we still have no evidence,
    # fetch the case paragraphs directly as a recovery path.
    if not evidence:
        match = CASE_UID_PATTERN.search(query)
        if match:
            case_uid = match.group(1)
            case_context = case_context_by_uid.get(case_uid) or _load_case_context(case_uid)
            if case_context:
                try:
                    paragraphs = get_case_paragraphs(case_uid, limit=max(8, limit))
                    evidence = [
                        {
                            "evidence_id": f"E{i}",
                            "case_uid": case_uid,
                            "case_title": case_context.get("case_title"),
                            "court_name": case_context.get("court_name"),
                            "judgment_year": case_context.get("judgment_year"),
                            "citation": case_context.get("primary_citation") or case_context.get("neutral_citation"),
                            "paragraph_id": p.get("paragraph_uid") or p.get("paragraph_id"),
                            "paragraph_number": p.get("paragraph_number"),
                            "page_number": p.get("page_number"),
                            "text": p.get("clean_text") or p.get("para_text"),
                            "score": None,
                            "match_type": "explicit_case_uid_fallback",
                            "context": case_context,
                        }
                        for i, p in enumerate(paragraphs, start=1)
                    ]
                except Exception:
                    evidence = []

    return {
        "query": query,
        "evidence": evidence,
        "semantic_chunks": semantic_chunks,
        "search": payload,
    }


def _build_selected_case_context(query: str, case_uid: str, limit: int) -> dict[str, Any]:
    """Superseded -- do not wire this back up.

    This loads the FIRST N paragraphs of a judgment by paragraph_number, which
    is the caption, the appearances and the procedural preamble. It was the
    evidence every Case Intelligence preset received, which is why all nine
    produced the same shallow answer regardless of what they asked for.

    Case-scoped retrieval now lives in `Backend/research/retrieval.py`, which
    ranks the case's semantic chunks against the preset's own vocabulary. This
    function is kept only because `selected_case_uid` remains part of
    build_context_pack's signature for callers outside the research path.
    """
    case_context = _load_case_context(case_uid)
    diagnostics: dict[str, Any] = {"selected_case_uid": case_uid, "case_bound": True}
    if not case_context:
        diagnostics["selected_case_error"] = "Selected case could not be resolved."
        return {"query": query, "evidence": [], "semantic_chunks": [], "search": {"results": [], "diagnostics": diagnostics}}

    try:
        paragraphs = get_case_paragraphs(case_uid, limit=max(8, min(limit, 24)))
    except Exception as exc:
        diagnostics["selected_case_error"] = f"Could not load selected case paragraphs: {exc}"
        paragraphs = []

    evidence = [
        {
            "evidence_id": f"E{i}",
            "case_uid": case_uid,
            "case_title": case_context.get("case_title"),
            "court_name": case_context.get("court_name"),
            "judgment_year": case_context.get("judgment_year"),
            "citation": case_context.get("primary_citation") or case_context.get("neutral_citation"),
            "paragraph_id": p.get("paragraph_uid") or p.get("paragraph_id"),
            "paragraph_number": p.get("paragraph_number"),
            "page_number": p.get("page_number"),
            "text": p.get("clean_text") or p.get("para_text"),
            "score": None,
            "match_type": "selected_case_paragraph",
            "context": case_context,
        }
        for i, p in enumerate(paragraphs, start=1)
        if p.get("clean_text") or p.get("para_text")
    ]
    if not evidence:
        diagnostics["selected_case_error"] = "No readable paragraphs are available for the selected case."
    return {
        "query": query,
        "evidence": evidence,
        "semantic_chunks": [],
        "search": {"results": [], "diagnostics": diagnostics},
    }


def _row_to_context(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "case_uid": row.get("case_uid"),
        "case_title": row.get("case_title"),
        "court_name": row.get("court_name"),
        "court_code": row.get("court_code"),
        "judgment_year": row.get("judgment_year"),
        "primary_citation": row.get("primary_citation"),
        "neutral_citation": row.get("neutral_citation"),
        "petitioner": row.get("petitioner"),
        "respondent": row.get("respondent"),
        "summary": row.get("summary"),
        "acts": row.get("acts"),
        "sections": row.get("sections"),
        "subjects": row.get("subjects"),
        "judges": row.get("judges"),
    }


def _load_case_contexts_bulk(case_uids: set[str]) -> dict[str, dict[str, Any]]:
    """Batch-load case context for a set of case_uids in a single query."""
    if not case_uids:
        return {}

    rows = fetch_all(
        f"""
        SELECT {_CASE_CONTEXT_COLUMNS}
        FROM legal_cases c
        WHERE c.case_uid = ANY(%s)
        """,
        [list(case_uids)],
    )
    return {row["case_uid"]: _row_to_context(row) for row in rows if row.get("case_uid")}


def _load_case_context(case_uid: str | None) -> dict[str, Any]:
    """Single-uid lookup, kept for the recovery/fallback paths that only need one."""
    if not case_uid:
        return {}

    rows = fetch_all(
        f"""
        SELECT {_CASE_CONTEXT_COLUMNS}
        FROM legal_cases c
        WHERE c.case_uid = %s
        LIMIT 1
        """,
        [case_uid],
    )
    if not rows:
        return {}
    return _row_to_context(rows[0])
