from __future__ import annotations

from typing import Any


def verify_citations(answer: str, evidence: list[dict[str, Any]]) -> dict[str, Any]:
    """Which retrieved passages the answer points at.

    A count of markers, kept for the report's `citation_status`. Whether what
    the answer *says* is in those passages is a different and harder question,
    answered by `rag/citation_verifier.py`; this never decides the badge.
    """
    if not answer.strip():
        return {"status": "empty", "supported": False, "warnings": ["No answer generated."]}
    if not evidence:
        return {"status": "insufficient_evidence", "supported": False, "warnings": ["No retrieved evidence available."]}
    cited_ids = [e["evidence_id"] for e in evidence if e.get("evidence_id")]
    referenced = [eid for eid in cited_ids if f"[{eid}]" in answer]
    warnings = []
    if not referenced:
        warnings.append("Answer does not cite evidence IDs explicitly.")
    return {"status": "cited" if referenced else "uncited", "supported": bool(referenced), "evidence_ids": cited_ids,
            "referenced_evidence_ids": referenced, "warnings": warnings}
