from __future__ import annotations

from typing import Any
from uuid import uuid4

from Backend.db import execute, table_exists, as_jsonb


def create_correction_candidate(case_id: int, case_uid: str, field_name: str, current_value: str | None, suggested_value: str, *, confidence: float, reason: str, evidence: dict[str, Any] | None = None, source: str = "backend") -> None:
    if not table_exists("metadata_correction_candidates") or not suggested_value:
        return
    status = "auto_approved" if confidence >= 0.95 and evidence else "pending"
    execute(
        """
        INSERT INTO metadata_correction_candidates(
            correction_uid, case_id, case_uid, field_name, current_value, suggested_value,
            normalized_current_value, normalized_suggested_value, confidence, source, reason,
            evidence, auto_apply_eligible, status, raw_data
        ) VALUES (%s, %s, %s, %s, %s, %s, fn_normalize_case_query(%s), fn_normalize_case_query(%s), %s, %s, %s, %s, %s, %s, %s)
        """,
        [str(uuid4()), case_id, case_uid, field_name, current_value, suggested_value, current_value or "", suggested_value, confidence, source, reason, as_jsonb(evidence or {}), confidence >= 0.95, status, as_jsonb({"created_by": "backend_v5"})],
    )
