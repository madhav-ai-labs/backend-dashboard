from __future__ import annotations

from collections import Counter
from typing import Any

from Backend.precedent.service import NEGATIVE_TYPES, POSITIVE_TYPES, get_precedent_profile


def _relationship_bucket(rel_type: str | None) -> str:
    value = (rel_type or "").lower().strip()
    if value in NEGATIVE_TYPES:
        return "negative"
    if value in POSITIVE_TYPES:
        return "positive"
    return "neutral"


def analyze_treatment(case_uid: str, *, limit: int = 100) -> dict[str, Any]:
    """Return a typed treatment analysis for a case.

    This is intentionally deterministic and DB-backed. It does not hallucinate a
    treatment status; it summarizes signals already present in
    case_relationships/case_authority_scores.
    """
    profile = get_precedent_profile(case_uid, limit=limit)
    rels = list(profile.get("incoming_relationships") or []) + list(profile.get("outgoing_relationships") or [])
    counts = Counter((r.get("relationship_type") or "unknown").lower() for r in rels)
    bucket_counts = Counter(_relationship_bucket(r.get("relationship_type")) for r in rels)

    negative_rels = [r for r in rels if _relationship_bucket(r.get("relationship_type")) == "negative"]
    positive_rels = [r for r in rels if _relationship_bucket(r.get("relationship_type")) == "positive"]

    authority = profile.get("authority") or {}
    status = authority.get("precedent_status") or "unknown"
    risk_level = "low"
    if negative_rels or status in NEGATIVE_TYPES:
        risk_level = "high"
    elif bucket_counts.get("neutral", 0) and not positive_rels:
        risk_level = "medium"

    return {
        "case_uid": case_uid,
        "precedent_status": status,
        "risk_level": risk_level,
        "authority_score": authority.get("authority_score"),
        "summary": {
            "positive_treatment_count": len(positive_rels),
            "negative_treatment_count": len(negative_rels),
            "neutral_treatment_count": bucket_counts.get("neutral", 0),
            "relationship_type_counts": dict(counts),
        },
        "warning": profile.get("negative_treatment_warning"),
        "top_negative_signals": negative_rels[:10],
        "top_positive_signals": positive_rels[:10],
        "source": "case_relationships + case_authority_scores",
    }
