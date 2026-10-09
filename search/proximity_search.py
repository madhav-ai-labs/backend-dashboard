from __future__ import annotations

from typing import Any

from Backend.db import fetch_all, fetch_one, rows_to_jsonable
from Backend.models import SearchFilters
from Backend.search.search_filters import build_case_filter_sql
from Backend.utils.text import contains_near, short_snippet


def proximity_search(left: str, right: str, distance: int = 5, ordered: bool = False, filters: SearchFilters | None = None, limit: int = 20, offset: int = 0) -> list[dict[str, Any]]:
    """Approximate proximity search.

    A candidate pool of paragraphs that contain both terms, then exact
    word-distance logic in Python. This keeps local setup free and avoids extra
    extensions. The pool comes from the stored, indexed `search_vector`; a term
    made only of stop words has no indexed form, and the pool is then found by
    substring, which reads every paragraph.
    """
    fsql, fparams = build_case_filter_sql(filters, "c")
    # Keep local/free search safe: do not pull huge candidate pools into Python.
    candidate_limit = min(max(limit * 10, 100), 500)
    indexed = int((fetch_one(
        "SELECT LEAST(numnode(plainto_tsquery('english', immutable_unaccent(%s))), "
        "             numnode(plainto_tsquery('english', immutable_unaccent(%s)))) AS n", [left, right]) or {}).get("n") or 0) > 0
    if indexed:
        both_terms = ("p.search_vector @@ (plainto_tsquery('english', immutable_unaccent(%s)) "
                      "&& plainto_tsquery('english', immutable_unaccent(%s)))")
        term_params = [left, right]
    else:
        both_terms = ("COALESCE(p.clean_text, p.para_text, '') ILIKE %s "
                      "AND COALESCE(p.clean_text, p.para_text, '') ILIKE %s")
        term_params = [f"%{left}%", f"%{right}%"]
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
        WHERE {both_terms}
        {fsql}
        ORDER BY p.importance_score DESC NULLS LAST, p.id
        LIMIT %s OFFSET %s
        """,
        [*term_params, *fparams, candidate_limit, offset],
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
