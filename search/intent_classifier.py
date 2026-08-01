from __future__ import annotations

from typing import Any


def detect_research_intent(query: str, *, case_name: str | None = None) -> dict[str, Any]:
    """Lightweight Research Mode intent classifier for migration.

    This intentionally keeps the logic small and composable so it can be
    inserted into the current `Backend-main` search path without copying the
    entire old monolithic MVP file.
    """
    q = (query or "").strip().lower()
    question_markers = [
        "what was held",
        "what did",
        "what is held",
        "ratio",
        "what was decided",
        "what was the order",
        "what was the judgment",
        "what was the verdict",
        "what does",
        "what court said",
        "principle",
        "laid down",
        "propounded",
        "what is",
        "what are",
        "explain",
        "meaning",
        "define",
        "whether",
        "how did",
    ]

    is_case_question = bool(case_name) and any(marker in q for marker in question_markers)
    if is_case_question:
        return {
            "output_type": "case_answer",
            "intent": "case_answer",
            "is_case_query": True,
            "is_generic": False,
            "case_name": case_name,
        }

    if any(marker in q for marker in ["citation", "precedent", "cited by", "followed", "distinguished", "applied"]):
        return {
            "output_type": "citation_graph",
            "intent": "citation_graph",
            "is_case_query": bool(case_name),
            "is_generic": False,
            "case_name": case_name,
        }

    if any(marker in q for marker in ["section", "article", "act ", "statute", "bare act", "clause"]):
        return {
            "output_type": "law",
            "intent": "law",
            "is_case_query": bool(case_name),
            "is_generic": False,
            "case_name": case_name,
        }

    if any(marker in q for marker in ["cases on", "cases related", "list of cases", "find cases"]):
        return {
            "output_type": "table",
            "intent": "table",
            "is_case_query": False,
            "is_generic": True,
            "case_name": None,
        }

    return {
        "output_type": "answer",
        "intent": "answer",
        "is_case_query": bool(case_name),
        "is_generic": True,
        "case_name": case_name,
    }
