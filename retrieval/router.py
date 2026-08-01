from __future__ import annotations

from Backend.models import SearchFilters
from Backend.search.research_search_service import search as run_search


def route_query(mode: str, query: str, conn=None, filters: SearchFilters | None = None, limit: int = 20, case_context: str | None = None):
    # Compatibility adapter for old frontend/backend calls.
    include_paragraphs = mode in {"research", "study"}
    return run_search(query, filters, mode=mode, limit=limit, include_paragraphs=include_paragraphs)
