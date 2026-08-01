from __future__ import annotations

from typing import Any

from Backend.db import fetch_all, rows_to_jsonable
from Backend.search.search_filters import build_case_filter_sql
from Backend.models import SearchFilters


def citation_search(query: str, filters: SearchFilters | None = None, limit: int = 20, offset: int = 0) -> list[dict[str, Any]]:
    value = (query or "").strip()
    if not value:
        return []
    fsql, fparams = build_case_filter_sql(filters, "c")

    # Exact citation matches first; fuzzy citation matching only gets a lower score
    # and only for non-trivial identifiers to reduce false positives.
    fuzzy_enabled = len(value) >= 8
    rows = fetch_all(
        f"""
        SELECT DISTINCT
            c.id AS case_id,
            c.case_uid,
            c.case_title,
            c.court_name,
            c.judgment_year,
            c.primary_citation,
            c.neutral_citation,
            c.petitioner,
            c.respondent,
            CASE
                WHEN c.primary_citation = %s OR c.neutral_citation = %s OR %s = ANY(COALESCE(c.all_citations, ARRAY[]::text[])) THEN 1.0
                WHEN lc.citation_text = %s OR lc.normalized_citation = %s THEN 0.98
                ELSE 0.82
            END::float AS score,
            'citation' AS match_type,
            NULL::text AS snippet
        FROM legal_cases c
        LEFT JOIN legal_citations lc ON lc.case_id = c.id
        WHERE (
            c.primary_citation = %s OR
            c.neutral_citation = %s OR
            %s = ANY(COALESCE(c.all_citations, ARRAY[]::text[])) OR
            lc.citation_text = %s OR
            lc.normalized_citation = %s OR
            (%s AND (c.primary_citation ILIKE %s OR c.neutral_citation ILIKE %s OR lc.citation_text ILIKE %s OR lc.normalized_citation ILIKE %s))
        )
        {fsql}
        ORDER BY score DESC, c.judgment_year DESC NULLS LAST, c.case_title
        LIMIT %s OFFSET %s
        """,
        [
            value, value, value, value, value,
            value, value, value, value, value,
            fuzzy_enabled, f"%{value}%", f"%{value}%", f"%{value}%", f"%{value}%",
            *fparams, limit, offset,
        ],
    )
    return rows_to_jsonable(rows)
