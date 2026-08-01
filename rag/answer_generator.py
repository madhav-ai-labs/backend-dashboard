from __future__ import annotations

from typing import Any

from Backend.config import get_settings
from Backend.llm.adapter import generate_llm_answer


def generate_answer(query: str, evidence: list[dict[str, Any]], *, style: str = "research") -> str:
    """Build an answer from retrieved evidence, using the LLM when available.

    The endpoint must remain usable even when Ollama or another LLM backend is
    unavailable. In that case the service falls back to a deterministic,
    evidence-based response instead of crashing.
    """
    settings = get_settings()
    if not evidence:
        return "I could not verify this from the available material."

    if settings.enable_llm:
        try:
            return generate_llm_answer(query, evidence, style=style)
        except Exception as exc:
            # Keep the API responsive when the LLM backend is down or misconfigured.
            return _build_evidence_fallback(query, evidence, reason=str(exc))

    return _build_evidence_fallback(query, evidence)


def _build_evidence_fallback(query: str, evidence: list[dict[str, Any]], *, reason: str | None = None) -> str:
    lines = [f"Based on the retrieved source material for: {query}", ""]
    for e in evidence[:8]:
        label = e.get("evidence_id")
        title = e.get("case_title") or e.get("case_uid")
        court = e.get("court_name") or "Unknown court"
        year = e.get("judgment_year") or "Unknown year"
        para = e.get("paragraph_number")
        citation = e.get("citation") or "No citation available"
        text = e.get("text") or ""
        para_label = f", para {para}" if para else ""
        lines.append(f"- [{label}] {title} ({court}, {year}{para_label}; {citation}): {text}")
    lines.append("")
    if reason:
        lines.append(f"Verification note: the LLM backend was unavailable ({reason}), so this response is limited to retrieved evidence.")
    else:
        lines.append("Verification note: this response is limited to retrieved evidence. Use the linked case/paragraphs for final legal verification.")
    return "\n".join(lines)
