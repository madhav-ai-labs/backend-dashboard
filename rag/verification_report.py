from __future__ import annotations

from typing import Any

from Backend.rag.citation_guard import verify_citations
from Backend.rag.hallucination_guard import guard_answer


def build_verification_report(
    answer: str,
    evidence: list[dict[str, Any]],
    *,
    expected_case_uid: str | None = None,
    guarded: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """What the reader is told about an answer.

    `guarded` is the verdict `guard_answer` already reached for this answer.
    Passing it in means the answer is checked once: the check looks names and
    citations up in the corpus, and doing that twice would be twice the queries
    for the same result.
    """
    citation = verify_citations(answer, evidence)
    hallu = guarded if guarded is not None else guard_answer(answer, evidence, expected_case_uid=expected_case_uid)
    return {
        "verification_status": hallu.get("verification_status"),
        "answer_allowed": hallu.get("allowed"),
        "citation_status": citation.get("status"),
        "warnings": citation.get("warnings", []),
        "unsupported_claims": hallu.get("unsupported_claims", []),
        # Counts of what was checked and what failed, so a caveat can be specific.
        "checks": hallu.get("checks") or {},
        "evidence_count": len(evidence),
    }
