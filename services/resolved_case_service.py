from __future__ import annotations

from typing import Any

from Backend.db import fetch_all, fetch_one, rows_to_jsonable, to_jsonable, view_exists

RESOLVED_SELECT = """
    id AS case_id,
    case_uid,
    resolved_case_title AS case_title,
    resolved_petitioner AS petitioner,
    resolved_respondent AS respondent,
    resolved_court_name AS court_name,
    resolved_court_code AS court_code,
    resolved_primary_citation AS primary_citation,
    resolved_neutral_citation AS neutral_citation,
    resolved_judgment_date AS judgment_date,
    resolved_judgment_year AS judgment_year,
    resolved_case_number AS case_number,
    resolved_case_type AS case_type,
    bench,
    judges,
    advocates,
    disposition,
    outcome,
    acts,
    sections,
    articles,
    subjects,
    topics,
    legal_doctrines,
    raw_summary AS summary,
    pdf_url,
    local_pdf_path,
    metadata_confidence,
    extraction_confidence,
    quality_score,
    has_approved_metadata_healing,
    pending_correction_count,
    created_at,
    updated_at
"""

RAW_SELECT = """
    id AS case_id,
    case_uid,
    case_title,
    petitioner,
    respondent,
    court_name,
    court_code,
    primary_citation,
    neutral_citation,
    judgment_date,
    judgment_year,
    case_number,
    case_type,
    bench,
    judges,
    advocates,
    disposition,
    outcome,
    acts,
    sections,
    articles,
    subjects,
    topics,
    legal_doctrines,
    summary,
    pdf_url,
    local_pdf_path,
    metadata_confidence,
    extraction_confidence,
    quality_score,
    false AS has_approved_metadata_healing,
    0 AS pending_correction_count,
    created_at,
    updated_at
"""


def get_case_by_uid(case_uid: str) -> dict[str, Any] | None:
    if view_exists("v_resolved_cases"):
        row = fetch_one(f"SELECT {RESOLVED_SELECT} FROM v_resolved_cases WHERE case_uid = %s", [case_uid])
    else:
        row = fetch_one(f"SELECT {RAW_SELECT} FROM legal_cases WHERE case_uid = %s", [case_uid])
    return to_jsonable(row) if row else None


def get_case_by_id(case_id: int) -> dict[str, Any] | None:
    if view_exists("v_resolved_cases"):
        row = fetch_one(f"SELECT {RESOLVED_SELECT} FROM v_resolved_cases WHERE id = %s", [case_id])
    else:
        row = fetch_one(f"SELECT {RAW_SELECT} FROM legal_cases WHERE id = %s", [case_id])
    return to_jsonable(row) if row else None


def list_cases(limit: int = 20, offset: int = 0) -> list[dict[str, Any]]:
    if view_exists("v_resolved_cases"):
        rows = fetch_all(f"SELECT {RESOLVED_SELECT} FROM v_resolved_cases ORDER BY updated_at DESC NULLS LAST LIMIT %s OFFSET %s", [limit, offset])
    else:
        rows = fetch_all(f"SELECT {RAW_SELECT} FROM legal_cases ORDER BY updated_at DESC NULLS LAST LIMIT %s OFFSET %s", [limit, offset])
    return rows_to_jsonable(rows)
