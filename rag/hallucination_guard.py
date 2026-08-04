from __future__ import annotations

from typing import Any
import re


VERIFICATION_VERIFIED = "verified"
VERIFICATION_WEAK = "weak"
VERIFICATION_INSUFFICIENT = "insufficient_evidence"


def guard_answer(
    answer: str,
    evidence: list[dict[str, Any]],
    *,
    expected_case_uid: str | None = None,
) -> dict[str, Any]:
    """Apply the final evidence gate to generated answers.

    Madhav-ai rule: no retrieved evidence means no legal answer.  When evidence
    exists, the deterministic/local generator is allowed, but the result is still
    labeled with a verification status that the frontend can display.
    """
    # A case-intelligence answer is only trustworthy when its source passages
    # belong to the case the user opened.  "Some evidence" from a different
    # search result must never earn a green Verified badge.
    if expected_case_uid:
        evidence = [item for item in evidence if item.get("case_uid") == expected_case_uid]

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
        (e.get("paragraph_id") or e.get("paragraph_number")) and (e.get("text") or e.get("para_text"))
        for e in evidence
    )
    # A green badge must mean the reader can actually locate the supporting
    # passage.  Evidence in the hidden request context is not enough.
    cited = bool(re.search(r"\[(?:E|S)\d+\]", answer or ""))
    status = VERIFICATION_VERIFIED if has_source_context and cited else VERIFICATION_WEAK
    return {"allowed": True, "answer": answer, "verification_status": status, "unsupported_claims": []}
