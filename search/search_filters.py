from __future__ import annotations

from typing import Any, List, Tuple

from Backend.models import SearchFilters


def _append_like(clauses: list[str], params: list[Any], field: str, value: str | None) -> None:
    if value:
        clauses.append(f"{field} ILIKE %s")
        params.append(f"%{value}%")


def _append_array_overlap(clauses: list[str], params: list[Any], field: str, values: list[str] | None) -> None:
    if values:
        clauses.append(f"COALESCE({field}, ARRAY[]::text[]) && %s::text[]")
        params.append(values)


def build_case_filter_sql(filters: SearchFilters | None, alias: str = "c") -> Tuple[str, List[Any]]:
    if not filters:
        return "", []

    clauses: list[str] = []
    params: list[Any] = []
    a = alias

    _append_like(clauses, params, f"{a}.court_name", filters.court)
    _append_like(clauses, params, f"{a}.court_code", filters.court_code)
    if filters.year:
        clauses.append(f"{a}.judgment_year = %s")
        params.append(filters.year)
    if filters.year_from:
        clauses.append(f"{a}.judgment_year >= %s")
        params.append(filters.year_from)
    if filters.year_to:
        clauses.append(f"{a}.judgment_year <= %s")
        params.append(filters.year_to)

    acts = list(filter(None, (filters.acts or []) + ([filters.act] if filters.act else [])))
    sections = list(filter(None, (filters.sections or []) + ([filters.section] if filters.section else [])))
    articles = list(filter(None, (filters.articles or []) + ([filters.article] if filters.article else [])))
    judges = list(filter(None, (filters.judges or []) + ([filters.judge] if filters.judge else [])))
    subjects = list(filter(None, (filters.subjects or []) + ([filters.subject] if filters.subject else [])))

    _append_array_overlap(clauses, params, f"{a}.acts", acts)
    _append_array_overlap(clauses, params, f"{a}.sections", sections)
    _append_array_overlap(clauses, params, f"{a}.articles", articles)
    _append_array_overlap(clauses, params, f"{a}.judges", judges)
    _append_array_overlap(clauses, params, f"{a}.subjects", subjects)

    _append_like(clauses, params, f"{a}.petitioner", filters.petitioner)
    _append_like(clauses, params, f"{a}.respondent", filters.respondent)
    if filters.party:
        clauses.append(f"({a}.petitioner ILIKE %s OR {a}.respondent ILIKE %s OR {a}.case_title ILIKE %s)")
        params.extend([f"%{filters.party}%", f"%{filters.party}%", f"%{filters.party}%"])
    if filters.citation:
        clauses.append(
            f"({a}.primary_citation ILIKE %s OR {a}.neutral_citation ILIKE %s OR %s = ANY(COALESCE({a}.all_citations, ARRAY[]::text[])))"
        )
        params.extend([f"%{filters.citation}%", f"%{filters.citation}%", filters.citation])
    if filters.case_uid:
        clauses.append(f"{a}.case_uid = %s")
        params.append(filters.case_uid)
    for neg in filters.negative_terms or []:
        if neg:
            clauses.append(f"concat_ws(' ', {a}.case_title, {a}.summary, {a}.petitioner, {a}.respondent) NOT ILIKE %s")
            params.append(f"%{neg}%")

    return (" AND " + " AND ".join(clauses), params) if clauses else ("", [])
