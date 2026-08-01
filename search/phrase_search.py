from __future__ import annotations

from typing import Any

from Backend.db import fetch_all, rows_to_jsonable
from Backend.models import SearchFilters
from Backend.search.search_filters import build_case_filter_sql
from Backend.utils.text import short_snippet


def exact_phrase_search(phrase: str, filters: SearchFilters | None = None, limit: int = 20, offset: int = 0) -> list[dict[str, Any]]:
    fsql, fparams = build_case_filter_sql(filters, "c")
    rows = fetch_all(
        f"""
        WITH paragraph_hits AS (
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
                (0.85 + COALESCE(p.importance_score,0) * 0.10)::float AS score,
                'exact_phrase_paragraph' AS match_type
            FROM legal_paragraphs p
            JOIN legal_cases c ON c.id = p.case_id
            WHERE COALESCE(p.clean_text, p.para_text, '') ILIKE %s
            {fsql}
            LIMIT %s OFFSET %s
        )
        SELECT * FROM paragraph_hits
        ORDER BY score DESC, judgment_year DESC NULLS LAST
        """,
        [f"%{phrase}%", *fparams, limit, offset],
    )
    out = []
    for r in rows_to_jsonable(rows):
        r["snippet"] = short_snippet(r.get("para_text"))
        out.append(r)
    return out
