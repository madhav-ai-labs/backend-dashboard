from __future__ import annotations

from typing import Any

from Backend.db import fetch_all, rows_to_jsonable
from Backend.models import SearchFilters
from Backend.search.search_filters import build_case_filter_sql


def party_search(query: str, filters: SearchFilters | None = None, limit: int = 20, offset: int = 0) -> list[dict[str, Any]]:
    fsql, fparams = build_case_filter_sql(filters, "c")
    rows = fetch_all(
        f"""
        SELECT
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
              WHEN c.petitioner ILIKE %s OR c.respondent ILIKE %s THEN 0.95
              ELSE 0.70
            END::float AS score,
            'party' AS match_type,
            NULL::text AS snippet
        FROM legal_cases c
        WHERE (c.petitioner ILIKE %s OR c.respondent ILIKE %s OR c.case_title ILIKE %s)
        {fsql}
        ORDER BY score DESC, c.judgment_year DESC NULLS LAST
        LIMIT %s OFFSET %s
        """,
        [f"%{query}%", f"%{query}%", f"%{query}%", f"%{query}%", f"%{query}%", *fparams, limit, offset],
    )
    return rows_to_jsonable(rows)
