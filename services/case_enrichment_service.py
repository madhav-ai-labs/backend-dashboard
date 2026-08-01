from __future__ import annotations

from typing import Any
from uuid import uuid4

from Backend.config import get_settings
from Backend.db import execute, fetch_all, fetch_one, rows_to_jsonable, table_exists

ENRICHMENT_TABS = [
    "summary", "key_facts", "judgment_analysis", "quick_brief", "legal_test",
    "arguments", "weaknesses", "strategy", "fact_vs_law", "citation_analysis"
]


def get_enrichments(case_uid: str) -> list[dict[str, Any]]:
    if not table_exists("llm_case_enrichments"):
        return []
    rows = fetch_all(
        """
        SELECT enrichment_uid, case_id, case_uid, enrichment_type, model_name, prompt_version,
               content, content_json, evidence_paragraph_ids, evidence_chunk_ids, evidence_citation_ids,
               evidence_summary, confidence, status, created_at, updated_at
        FROM llm_case_enrichments
        WHERE case_uid = %s AND status = 'active'
        ORDER BY enrichment_type, updated_at DESC
        """,
        [case_uid],
    )
    return rows_to_jsonable(rows)


def get_enrichment_map(case_uid: str) -> dict[str, Any]:
    out = {tab: None for tab in ENRICHMENT_TABS}
    for item in get_enrichments(case_uid):
        out[item["enrichment_type"]] = item
    return out


def ensure_placeholder_enrichment(case_id: int, case_uid: str, enrichment_type: str, content: str) -> None:
    if not table_exists("llm_case_enrichments"):
        return
    execute(
        """
        INSERT INTO llm_case_enrichments(enrichment_uid, case_id, case_uid, enrichment_type, model_name, prompt_version, content, confidence, status, generated_by)
        VALUES (%s, %s, %s, %s, 'local-placeholder', 'v5-no-llm', %s, 0.40, 'active', 'backend')
        ON CONFLICT(case_uid, enrichment_type, model_name, prompt_version) DO NOTHING
        """,
        [str(uuid4()), case_id, case_uid, enrichment_type, content],
    )


def enrichments_status(case_uid: str) -> dict[str, Any]:
    current = get_enrichment_map(case_uid)
    missing = [k for k, v in current.items() if not v]
    return {
        "case_uid": case_uid,
        "llm_enabled": get_settings().enable_llm,
        "available": {k: bool(v) for k, v in current.items()},
        "missing": missing,
        "items": current,
    }
