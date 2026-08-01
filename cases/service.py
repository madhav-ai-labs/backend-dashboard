from __future__ import annotations

from typing import Any

from Backend.config import get_settings
from Backend.db import fetch_all, rows_to_jsonable, to_jsonable
from Backend.services.alias_learning_service import learn_opened_case
from Backend.services.case_enrichment_service import enrichments_status, get_enrichment_map
from Backend.services.case_identity_resolver import resolve_case_identity
from Backend.services.resolved_case_service import get_case_by_uid
from Backend.utils.text import short_snippet


def get_case_viewer(case_uid_or_identifier: str, *, query: str | None = None) -> dict[str, Any] | None:
    case = resolve_case_identity(case_uid_or_identifier)
    if not case:
        return None
    if query:
        learn_opened_case(query, case.get("case_id"), case.get("case_uid"))

    case_uid = case["case_uid"]
    # Do not expose case_uid to the frontend in the `case` payload; sanitize the case dict and other outputs
    sanitized_case = dict(case)
    sanitized_case.pop("case_uid", None)
    return {
        "case": sanitized_case,
        "enrichments": enrichments_status(case_uid),
        "paragraph_preview": get_case_paragraphs(case_uid, limit=25),
        "citations": get_case_citations(case_uid, limit=25),
        "relationships": get_case_relationships(case_uid, limit=25),
        "authority": get_case_authority(case_uid),
    }


def get_case_paragraphs(case_uid: str, limit: int = 100, offset: int = 0) -> list[dict[str, Any]]:
    rows = fetch_all(
        """
        SELECT id AS paragraph_id, paragraph_uid, paragraph_number, page_number, para_text, clean_text,
               para_type, section_heading, word_count, contains_citation, contains_statute,
               contains_ratio, contains_issue, contains_holding, importance_score, extraction_confidence
        FROM legal_paragraphs
        WHERE case_uid = %s
        ORDER BY paragraph_number NULLS LAST, id
        LIMIT %s OFFSET %s
        """,
        [case_uid, min(limit, get_settings().max_paragraphs_per_case), offset],
    )
    return rows_to_jsonable(rows)


def get_case_citations(case_uid: str, limit: int = 50) -> list[dict[str, Any]]:
    rows = fetch_all(
        """
        SELECT id, citation_text, normalized_citation, citation_type, source, confidence, raw_data, created_at
        FROM legal_citations
        WHERE case_uid = %s
        ORDER BY confidence DESC NULLS LAST, created_at DESC
        LIMIT %s
        """,
        [case_uid, limit],
    )
    return rows_to_jsonable(rows)


def get_case_relationships(case_uid: str, limit: int = 50) -> list[dict[str, Any]]:
    rows = fetch_all(
        """
        SELECT id, source_case_uid, target_case_uid, target_citation, target_case_title,
               relationship_type, context_paragraph_number, context_text, confidence, resolution_status, created_at
        FROM case_relationships
        WHERE source_case_uid = %s OR target_case_uid = %s
        ORDER BY confidence DESC NULLS LAST, created_at DESC
        LIMIT %s
        """,
        [case_uid, case_uid, limit],
    )
    return rows_to_jsonable(rows)


def get_case_authority(case_uid: str) -> dict[str, Any] | None:
    rows = fetch_all(
        """
        SELECT case_uid, cited_by_count, referred_count, relied_on_count, followed_count,
               approved_count, applied_count, explained_count, distinguished_count,
               questioned_count, doubted_count, overruled_count, reversed_count,
               authority_score, negative_treatment_score, precedent_status, confidence, updated_at
        FROM case_authority_scores
        WHERE case_uid = %s
        LIMIT 1
        """,
        [case_uid],
    )
    return rows_to_jsonable(rows)[0] if rows else None
