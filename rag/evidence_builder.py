from __future__ import annotations

import logging
from typing import Any

from Backend.search.research_search_service import search as run_search

log = logging.getLogger("madhav.rag")


def build_evidence(query: str, *, filters=None, limit: int = 12) -> dict[str, Any]:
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

    evidence = []
    for i, row in enumerate(payload.get("results", []), start=1):
        if row.get("snippet") or row.get("paragraph_id"):
            evidence.append({
                "evidence_id": f"E{i}",
                "case_uid": row.get("case_uid"),
                "case_title": row.get("case_title"),
                "court_name": row.get("court_name"),
                "judgment_year": row.get("judgment_year"),
                "citation": row.get("primary_citation") or row.get("neutral_citation"),
                "paragraph_id": row.get("paragraph_id"),
                "paragraph_number": row.get("paragraph_number"),
                "page_number": row.get("page_number"),
                "text": row.get("snippet"),
                "score": row.get("score"),
                "match_type": row.get("match_type"),
            })
    return {"query": query, "evidence": evidence, "search": payload}
