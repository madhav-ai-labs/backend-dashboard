from __future__ import annotations

from typing import Any

from Backend.db import fetch_one
from Backend.services.resolved_case_service import get_case_by_uid


def resolve_case_identity(identifier: str) -> dict[str, Any] | None:
    """Resolve a case using case_uid, citation, alias/query mapping, then title similarity."""
    if not identifier:
        return None
    value = identifier.strip()

    direct = get_case_by_uid(value)
    if direct:
        direct["resolution_method"] = "case_uid"
        return direct

    # Exact citation matching first to avoid false positives on short citation fragments.
    row = fetch_one(
        """
        SELECT c.id, c.case_uid
        FROM legal_cases c
        WHERE c.primary_citation = %s
           OR c.neutral_citation = %s
           OR %s = ANY(COALESCE(c.all_citations, ARRAY[]::text[]))
        LIMIT 1
        """,
        [value, value, value],
    )
    if row:
        case = get_case_by_uid(row["case_uid"])
        if case:
            case["resolution_method"] = "exact_citation"
            return case

    # Controlled fuzzy citation fallback only for reasonably long identifiers.
    if len(value) >= 8:
        row = fetch_one(
            """
            SELECT c.id, c.case_uid
            FROM legal_cases c
            WHERE c.primary_citation ILIKE %s
               OR c.neutral_citation ILIKE %s
            ORDER BY similarity(COALESCE(c.primary_citation, c.neutral_citation, ''), %s) DESC NULLS LAST
            LIMIT 1
            """,
            [f"%{value}%", f"%{value}%", value],
        )
        if row:
            case = get_case_by_uid(row["case_uid"])
            if case:
                case["resolution_method"] = "fuzzy_citation"
                return case

    row = fetch_one(
        """
        SELECT case_uid FROM v_case_search_aliases
        WHERE normalized_alias = fn_normalize_case_query(%s)
           OR normalized_query = fn_normalize_case_query(%s)
           OR normalized_resolved_title = fn_normalize_case_query(%s)
        ORDER BY GREATEST(COALESCE(alias_confidence,0), COALESCE(query_mapping_confidence,0)) DESC NULLS LAST
        LIMIT 1
        """,
        [value, value, value],
    )
    if row:
        case = get_case_by_uid(row["case_uid"])
        if case:
            case["resolution_method"] = "alias_or_query_mapping"
            return case

    row = fetch_one(
        """
        SELECT case_uid FROM legal_cases
        WHERE case_title ILIKE %s OR petitioner ILIKE %s OR respondent ILIKE %s
        ORDER BY similarity(COALESCE(case_title,''), %s) DESC NULLS LAST
        LIMIT 1
        """,
        [f"%{value}%", f"%{value}%", f"%{value}%", value],
    )
    if row:
        case = get_case_by_uid(row["case_uid"])
        if case:
            case["resolution_method"] = "title_similarity"
            return case
    return None
