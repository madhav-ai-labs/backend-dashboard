from __future__ import annotations

from typing import Any

from Backend.db import fetch_all, fetch_one, rows_to_jsonable, to_jsonable

NEGATIVE_TYPES = {"overruled", "partly_overruled", "reversed", "questioned", "doubted", "distinguished"}
POSITIVE_TYPES = {"relied_on", "followed", "approved", "applied", "explained", "cited", "referred"}


def get_precedent_profile(case_uid: str, depth: int = 1, limit: int = 100) -> dict[str, Any]:
    authority = fetch_one(
        """
        SELECT * FROM case_authority_scores WHERE case_uid = %s LIMIT 1
        """,
        [case_uid],
    )
    outgoing = fetch_all(
        """
        SELECT source_case_uid, target_case_uid, target_citation, target_case_title, relationship_type,
               context_paragraph_number, context_text, confidence, resolution_status, created_at
        FROM case_relationships
        WHERE source_case_uid = %s
        ORDER BY confidence DESC NULLS LAST, created_at DESC
        LIMIT %s
        """,
        [case_uid, limit],
    )
    incoming = fetch_all(
        """
        SELECT source_case_uid, target_case_uid, target_citation, target_case_title, relationship_type,
               context_paragraph_number, context_text, confidence, resolution_status, created_at
        FROM case_relationships
        WHERE target_case_uid = %s
        ORDER BY confidence DESC NULLS LAST, created_at DESC
        LIMIT %s
        """,
        [case_uid, limit],
    )
    negative = [r for r in incoming + outgoing if (r.get("relationship_type") or "").lower() in NEGATIVE_TYPES]
    positive = [r for r in incoming + outgoing if (r.get("relationship_type") or "").lower() in POSITIVE_TYPES]
    warning = None
    if authority and (authority.get("overruled_count") or 0) > 0:
        warning = "This case has overruled/reversed treatment signals. Verify before relying on it."
    elif negative:
        warning = "This case has negative treatment signals. Verify before relying on it."
    return {
        "authority": to_jsonable(authority) if authority else None,
        "positive_treatment_count": len(positive),
        "negative_treatment_count": len(negative),
        "negative_treatment_warning": warning,
        "incoming_relationships": rows_to_jsonable(incoming),
        "outgoing_relationships": rows_to_jsonable(outgoing),
    }


def citation_chain(case_uid: str, limit: int = 100) -> dict[str, Any]:
    rows = fetch_all(
        """
        WITH RECURSIVE graph AS (
            SELECT source_case_uid, target_case_uid, target_citation, target_case_title, relationship_type, confidence, 1 AS depth
            FROM case_relationships
            WHERE source_case_uid = %s
            UNION ALL
            SELECT cr.source_case_uid, cr.target_case_uid, cr.target_citation, cr.target_case_title, cr.relationship_type, cr.confidence, graph.depth + 1
            FROM case_relationships cr
            JOIN graph ON cr.source_case_uid = graph.target_case_uid
            WHERE graph.depth < 2
        )
        SELECT * FROM graph
        ORDER BY depth, confidence DESC NULLS LAST
        LIMIT %s
        """,
        [case_uid, limit],
    )
    return {"chain": rows_to_jsonable(rows)}
