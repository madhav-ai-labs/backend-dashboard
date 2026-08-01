from __future__ import annotations

from typing import Any


def _case_name_for(result: Any) -> str:
    if isinstance(result, dict):
        return str(result.get("case_title") or result.get("case_name") or "")
    return str(getattr(result, "case_name", "") or getattr(result, "case_title", "") or "")


def boost_case_name_matches(query: str, results: list[Any]) -> list[Any]:
    """Move exact case-name matches ahead of generic results.

    This keeps the MVP heuristic in a small, isolated helper so it can be
    adopted in the current backend without importing the monolithic research
    module wholesale.
    """
    q = (query or "").lower()
    exact = []
    other = []

    for result in results:
        case_name = _case_name_for(result).lower()
        hits = sum(1 for token in q.split() if len(token) > 2 and token in case_name)
        if hits >= 2:
            exact.append(result)
        else:
            other.append(result)

    return exact + other
