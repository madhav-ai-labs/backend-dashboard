from __future__ import annotations

from typing import Any


def extract_judgment_paragraph(paragraphs: list[dict[str, Any]]) -> dict[str, Any]:
    for p in paragraphs:
        if p.get("contains_holding") or p.get("contains_ratio") or (p.get("para_type") in {"holding", "ratio", "decision"}):
            return {"paragraph_id": p.get("paragraph_id") or p.get("id"), "judgment_text": p.get("para_text") or p.get("text") or ""}
    first = paragraphs[0] if paragraphs else {}
    return {"paragraph_id": first.get("paragraph_id") or first.get("id"), "judgment_text": first.get("para_text") or first.get("text") or ""}


def generate_case_summary(case_name: str, judgment_text: str, acts=None, all_paragraphs=None) -> str:
    parts = [f"Case: {case_name}"]
    if acts:
        parts.append("Acts/sections referred: " + ", ".join(map(str, acts[:8] if isinstance(acts, list) else [acts])))
    if judgment_text:
        parts.append("Key extracted paragraph: " + judgment_text[:1200])
    return "\n".join(parts)
