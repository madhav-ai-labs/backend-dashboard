from __future__ import annotations

from typing import Any

from Backend.rag import citation_verifier

VERIFICATION_VERIFIED = "verified"
VERIFICATION_PARTIAL = "partially_verified"
VERIFICATION_UNVERIFIED = "unverified"
VERIFICATION_INSUFFICIENT = "insufficient_evidence"
#: What "unverified" and "partially verified" were called together before the
#: answer was actually checked. Still read: analyses archived under it keep it.
VERIFICATION_WEAK = "weak"


def guard_answer(
    answer: str,
    evidence: list[dict[str, Any]],
    *,
    expected_case_uid: str | None = None,
    corpus: citation_verifier.Corpus | None = None,
) -> dict[str, Any]:
    """Apply the final evidence gate to generated answers.

    Madhav-ai rule: no retrieved evidence means no legal answer.  When evidence
    exists the answer is allowed, and labelled with what a check of it found:
    `verified` only when every marker, named authority, reporter citation and
    quotation in it is in the retrieved passages (`rag/citation_verifier.py`).
    The label is the product's claim about the answer, so it is earned here and
    nowhere else.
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

    checked = citation_verifier.verify(answer, evidence, corpus=corpus)
    status = checked["status"]
    unsupported = list(checked["unsupported"])

    # A green badge must mean the reader can actually locate the supporting
    # passage.  Evidence with no paragraph to open is not enough for that.
    has_source_context = any(
        (e.get("paragraph_id") or e.get("paragraph_number")) and (e.get("text") or e.get("para_text"))
        for e in evidence
    )
    if status == VERIFICATION_VERIFIED and not has_source_context:
        status = VERIFICATION_PARTIAL
        unsupported.append("The retrieved passages carry no paragraph reference a reader could open.")
    return {
        "allowed": True,
        "answer": answer,
        "verification_status": status,
        "unsupported_claims": unsupported,
        "checks": checked["checks"],
    }
