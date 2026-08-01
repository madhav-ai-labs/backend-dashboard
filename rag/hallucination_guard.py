from __future__ import annotations

from typing import Any


VERIFICATION_VERIFIED = "verified"
VERIFICATION_WEAK = "weak"
VERIFICATION_INSUFFICIENT = "insufficient_evidence"


def guard_answer(answer: str, evidence: list[dict[str, Any]]) -> dict[str, Any]:
    """Apply the final evidence gate to generated answers.

    Madhav-ai rule: no retrieved evidence means no legal answer.  When evidence
    exists, the deterministic/local generator is allowed, but the result is still
    labeled with a verification status that the frontend can display.
    """
    if not evidence:
        return {
            "allowed": False,
            "answer": "I could not verify this from the available material.",
            "verification_status": VERIFICATION_INSUFFICIENT,
            "unsupported_claims": ["No source-backed evidence was retrieved."],
        }

    # If the evidence packet exists but has no paragraph/citation/title context,
    # keep the answer allowed but make the status visibly weaker.
    has_source_context = any(
        e.get("case_uid") or e.get("case_title") or e.get("citation") or e.get("paragraph_number")
        for e in evidence
    )
    status = VERIFICATION_VERIFIED if has_source_context else VERIFICATION_WEAK
    return {"allowed": True, "answer": answer, "verification_status": status, "unsupported_claims": []}
