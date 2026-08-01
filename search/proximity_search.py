from __future__ import annotations

from typing import Any

from Backend.db import fetch_all, rows_to_jsonable
from Backend.models import SearchFilters
from Backend.search.search_filters import build_case_filter_sql
from Backend.utils.text import contains_near, short_snippet


def proximity_search(left: str, right: str, distance: int = 5, ordered: bool = False, filters: SearchFilters | None = None, limit: int = 20, offset: int = 0) -> list[dict[str, Any]]:
    """Approximate proximity search.

    We first use SQL ILIKE to get a safe candidate pool, then apply exact word-distance
    logic in Python. This keeps local setup free and avoids extra extensions.
    """
    fsql, fparams = build_case_filter_sql(filters, "c")
    # Keep local/free search safe: do not pull huge candidate pools into Python.
    candidate_limit = min(max(limit * 10, 100), 200)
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
            p.id AS paragraph_id,
            p.paragraph_number,
            p.page_number,
            p.para_text,
            (0.80 + COALESCE(p.importance_score,0) * 0.10)::float AS score,
            'proximity_paragraph' AS match_type
        FROM legal_paragraphs p
        JOIN legal_cases c ON c.id = p.case_id
        WHERE COALESCE(p.clean_text, p.para_text, '') ILIKE %s
          AND COALESCE(p.clean_text, p.para_text, '') ILIKE %s
        {fsql}
        ORDER BY p.importance_score DESC NULLS LAST
        LIMIT %s OFFSET %s
        """,
        [f"%{left}%", f"%{right}%", *fparams, candidate_limit, offset],
    )
    filtered = []
    for r in rows_to_jsonable(rows):
        text = r.get("para_text") or ""
        if contains_near(text, left, right, distance, ordered):
            r["snippet"] = short_snippet(text)
            r["proximity"] = {"left": left, "right": right, "distance": distance, "ordered": ordered}
            filtered.append(r)
        if len(filtered) >= limit:
            break
    return filtered
