from __future__ import annotations

from typing import Any

from Backend.rag.citation_guard import verify_citations
from Backend.rag.hallucination_guard import guard_answer


def build_verification_report(
    answer: str,
    evidence: list[dict[str, Any]],
    *,
    expected_case_uid: str | None = None,
) -> dict[str, Any]:
    citation = verify_citations(answer, evidence)
    hallu = guard_answer(answer, evidence, expected_case_uid=expected_case_uid)
    return {
        "verification_status": hallu.get("verification_status"),
        "answer_allowed": hallu.get("allowed"),
        "citation_status": citation.get("status"),
        "warnings": citation.get("warnings", []),
        "unsupported_claims": hallu.get("unsupported_claims", []),
        "evidence_count": len(evidence),
    }
