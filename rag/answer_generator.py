from __future__ import annotations

import logging
from typing import Any
import re

from Backend.config import get_settings
from Backend.llm.adapter import generate_llm_answer

log = logging.getLogger("madhav.rag")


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
            answer = generate_llm_answer(query, evidence, style=style)
            return _ensure_source_labels(answer, evidence) if style == "case_analysis" else answer
        except Exception as exc:
            # Keep the API responsive when the LLM backend is down or misconfigured.
            # The reason stays in the log. The answer text is shown to the user,
            # and a provider's error message is not written for them.
            log.warning("answer generation fell back to evidence: %s: %s", type(exc).__name__, exc)
            return _build_evidence_fallback(query, evidence, reason="model unavailable")

    return _build_evidence_fallback(query, evidence)


def _ensure_source_labels(answer: str, evidence: list[dict[str, Any]]) -> str:
    """Keep a source trail visible even when a local model ignores citation instructions."""
    if not answer or not evidence or re.search(r"\[(?:E|S)\d+\]", answer):
        return answer
    labels = ", ".join(f"[{item['evidence_id']}]" for item in evidence[:8] if item.get("evidence_id"))
    return f"{answer.rstrip()}\n\nSource paragraphs: {labels}" if labels else answer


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
