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


def _with_query_fields(filters: SearchFilters | None, fields: dict) -> SearchFilters | None:
    """Fold the query's own field terms into the filters.

    The written query wins where both say something about the same axis: a
    lawyer who typed `year:2018` means 2018, whatever a caller passed
    alongside. In practice only one of the two is ever set now — the screen
    sends no filters at all — but `boolean_search` is also called directly, and
    silently dropping one of two conflicting constraints would be the worse
    failure.
    """
    if not fields:
        return filters
    data = filters.model_dump(exclude_none=True) if filters is not None else {}
    if "year" in fields:
        start, end = fields["year"]
        data["year_from"] = start
        data["year_to"] = end
        data.pop("year", None)
    if "court" in fields:
        value = fields["court"]
        # A short all-caps token is a code (`SC`); anything else is a name.
        key = "court_code" if len(value) <= 12 and value.upper() == value else "court"
        data[key] = value
    if "citation" in fields:
        data["citation"] = fields["citation"]
    return SearchFilters(**data)


def boolean_search(query: str, filters: SearchFilters | None = None, limit: int = 20, offset: int = 0,
                   on_phase: Callable[[str], None] | None = None) -> dict[str, Any]:
    """One boolean search over cases and paragraphs.

    Unlike the research search, this is genuinely ONE statement: the union of
    `case_hits` and `para_hits` is issued once, and all of the search's time is
    spent inside it. So there are only three phases, and the middle one is the
    entire search.

    Both halves match and rank on the stored, indexed vector columns
    (`case_search_vector`, `search_vector`). Matching an inline
    `to_tsvector(...)` instead returns the same rows without the index, and was
    what made a broad query take ~116 s; the broadest single term is now ~12 s.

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
        tsquery, terms, query_fields = to_postgres_tsquery(query)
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
    # A field term written in the query is a filter, and takes the same path a
    # filter has always taken. `year:2018`, `court:SC` and `citation:"…"` are
    # columns rather than text, so the parser lifts them out of the tsquery and
    # they arrive here — this is what replaced the filter panel the screen used
    # to carry beside the query.
    filters = _with_query_fields(filters, query_fields)
    case_filter_sql, case_filter_params = build_case_filter_sql(filters, "c")
    para_filter_sql, para_filter_params = build_case_filter_sql(filters, "c")

    try:
        rows = fetch_all(
            f"""
        WITH q AS (SELECT to_tsquery('english', immutable_unaccent(%s)) AS tsq),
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
                ts_rank_cd(c.case_search_vector, q.tsq)::float AS score,
                'boolean_case' AS match_type,
                c.summary AS snippet,
                NULL::bigint AS paragraph_id,
                NULL::int AS paragraph_number,
                NULL::int AS page_number
            FROM legal_cases c, q
            WHERE c.case_search_vector @@ q.tsq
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
                (ts_rank_cd(p.search_vector, q.tsq) + COALESCE(p.importance_score,0) * 0.12)::float AS score,
                'boolean_paragraph' AS match_type,
                left(p.para_text, 4000) AS snippet,
                p.id AS paragraph_id,
                p.paragraph_number,
                p.page_number
            FROM legal_paragraphs p
            JOIN legal_cases c ON c.id = p.case_id, q
            WHERE p.search_vector @@ q.tsq
            {para_filter_sql}
        )
        SELECT * FROM (
            SELECT * FROM case_hits
            UNION ALL
            SELECT * FROM para_hits
        ) hits
        ORDER BY score DESC NULLS LAST, judgment_year DESC NULLS LAST, case_id, paragraph_id NULLS FIRST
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
