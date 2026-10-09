from __future__ import annotations

from typing import Any

from Backend.db import fetch_all, rows_to_jsonable
from Backend.models import SearchFilters
from Backend.search.search_filters import build_case_filter_sql


def fuzzy_title_search(query: str, filters: SearchFilters | None = None, limit: int = 20, offset: int = 0,
                       *, trigram: bool = True) -> list[dict[str, Any]]:
    """Judgments whose title or parties contain the query — and, with `trigram`, ones that merely resemble it.

    The trigram branch is what forgives a misspelt party name. It is also the
    one part of a search that does not narrow as words are added: a longer
    query resembles a *different* set of titles ("Supreme Court anticipatory
    bail" resembles "Supreme Court Bar Association v. …"), so a topical query
    gained judgments by gaining a keyword. A caller searching a topic rather
    than a name passes `trigram=False` and gets the substring match alone,
    where a longer query can only match fewer titles.
    """
    fsql, fparams = build_case_filter_sql(filters, "c")
    # Uses pg_trgm if available. If similarity is not available, schema setup is incomplete.
    resembles = "c.case_title %% %s OR " if trigram else ""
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
            GREATEST(similarity(COALESCE(c.case_title,''), %s), similarity(COALESCE(c.petitioner,''), %s), similarity(COALESCE(c.respondent,''), %s))::float AS score,
            'fuzzy_title' AS match_type,
            NULL::text AS snippet
        FROM legal_cases c
        WHERE (
            {resembles}c.case_title ILIKE %s OR c.petitioner ILIKE %s OR c.respondent ILIKE %s
        )
        {fsql}
        ORDER BY score DESC NULLS LAST, c.judgment_year DESC NULLS LAST, c.id
        LIMIT %s OFFSET %s
        """,
        [query, query, query, *([query] if trigram else []), f"%{query}%", f"%{query}%", f"%{query}%",
         *fparams, limit, offset],
    )
    return rows_to_jsonable(rows)
