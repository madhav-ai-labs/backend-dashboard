from __future__ import annotations

import logging
from typing import Any, Callable

from Backend.boolean.parser import BooleanQueryError, to_postgres_tsquery
from Backend.db import fetch_all, rows_to_jsonable
from Backend.models import SearchFilters
from Backend.search.search_filters import build_case_filter_sql
from Backend.security.errors import report, safe_message
from Backend.utils.text import short_snippet

log = logging.getLogger("madhav.search")


def boolean_search(query: str, filters: SearchFilters | None = None, limit: int = 20, offset: int = 0,
                   on_phase: Callable[[str], None] | None = None) -> dict[str, Any]:
    """One boolean search over cases and paragraphs.

    Unlike the research search, this is genuinely ONE statement: the union of
    `case_hits` and `para_hits` is issued once, and the whole of a broad query's
    ~116 s is spent inside it. So there are only three phases, and the middle one
    is the entire search.

    That has a consequence worth stating where it is visible: a caller passing
    `JobContext.stage` as `on_phase` gets cancellation points either side of the
    query but NOT inside it. A Stop pressed while `searching` is reported is
    recorded and honoured, but it cannot free the database slot until the
    statement finishes or the statement timeout ends it. Do not offer a Stop
    here that claims otherwise.
    """
    def phase(name: str) -> None:
        if on_phase is not None:
            on_phase(name)

    phase("parse")
    try:
        tsquery, terms = to_postgres_tsquery(query)
    except BooleanQueryError as exc:
        return {
            "query": query,
            "tsquery": None,
            "terms": [],
            "total_returned": 0,
            "results": [],
            "warnings": [str(exc)],
        }

    phase("searching")
    case_filter_sql, case_filter_params = build_case_filter_sql(filters, "c")
    para_filter_sql, para_filter_params = build_case_filter_sql(filters, "c")

    try:
        rows = fetch_all(
            f"""
        WITH q AS (SELECT to_tsquery('english', %s) AS tsq),
        case_hits AS (
            SELECT
                c.id AS case_id,
                c.case_uid,
                c.case_title,
                c.court_name,
                c.court_code,
                c.judgment_year,
                c.primary_citation,
                c.neutral_citation,
                c.petitioner,
                c.respondent,
                c.acts,
                c.sections,
                c.judges,
                ts_rank_cd(to_tsvector('english', concat_ws(' ', c.case_title, c.petitioner, c.respondent, c.summary, c.primary_citation, c.neutral_citation)), q.tsq)::float AS score,
                'boolean_case' AS match_type,
                c.summary AS snippet,
                NULL::bigint AS paragraph_id,
                NULL::int AS paragraph_number,
                NULL::int AS page_number
            FROM legal_cases c, q
            WHERE to_tsvector('english', concat_ws(' ', c.case_title, c.petitioner, c.respondent, c.summary, c.primary_citation, c.neutral_citation)) @@ q.tsq
            {case_filter_sql}
        ),
        para_hits AS (
            SELECT
                c.id AS case_id,
                c.case_uid,
                c.case_title,
                c.court_name,
                c.court_code,
                c.judgment_year,
                c.primary_citation,
                c.neutral_citation,
                c.petitioner,
                c.respondent,
                c.acts,
                c.sections,
                c.judges,
                (ts_rank_cd(to_tsvector('english', COALESCE(p.clean_text, p.para_text, '')), q.tsq) + COALESCE(p.importance_score,0) * 0.12)::float AS score,
                'boolean_paragraph' AS match_type,
                p.para_text AS snippet,
                p.id AS paragraph_id,
                p.paragraph_number,
                p.page_number
            FROM legal_paragraphs p
            JOIN legal_cases c ON c.id = p.case_id, q
            WHERE to_tsvector('english', COALESCE(p.clean_text, p.para_text, '')) @@ q.tsq
            {para_filter_sql}
        )
        SELECT * FROM (
            SELECT * FROM case_hits
            UNION ALL
            SELECT * FROM para_hits
        ) hits
        ORDER BY score DESC NULLS LAST, judgment_year DESC NULLS LAST
        LIMIT %s OFFSET %s
        """,
            [tsquery, *case_filter_params, *para_filter_params, limit, offset],
        )
    except Exception as exc:
        # The driver's message names tables and columns. The caller is told the
        # search did not run; the log is told why.
        report(log, exc, "boolean search statement")
        return {
            "query": query,
            "tsquery": tsquery,
            "terms": terms,
            "total_returned": 0,
            "results": [],
            "warnings": [safe_message(exc, "The search could not be completed.")],
        }

    phase("snippets")
    out = []
    for r in rows_to_jsonable(rows):
        r["snippet"] = short_snippet(r.get("snippet"))
        out.append(r)
    return {"query": query, "tsquery": tsquery, "terms": terms, "total_returned": len(out), "results": out}
