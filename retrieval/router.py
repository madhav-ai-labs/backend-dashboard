from __future__ import annotations

from Backend.models import SearchFilters
from Backend.search.research_search_service import search as run_search

#: Where a study question is actually answered.
STUDY_ROUTE = "/study/answer/stream"


def route_query(mode: str, query: str, conn=None, filters: SearchFilters | None = None, limit: int = 20, case_context: str | None = None):
    # Compatibility adapter for old frontend/backend calls.
    include_paragraphs = mode in {"research", "study"}
    result = run_search(query, filters, mode=mode, limit=limit, include_paragraphs=include_paragraphs)
    if mode == "study":
        # This adapter has only ever searched. A caller that asked for study and
        # got a list of judgments back was being told, by omission, that the
        # list was the answer. Say that it is not, and where one is given.
        result["study"] = {"answered": False, "use": STUDY_ROUTE}
    return result
