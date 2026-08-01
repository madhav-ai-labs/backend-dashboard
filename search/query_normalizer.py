from __future__ import annotations


def normalize_research_query(query: str) -> str:
    """Normalize query text for better case-name matching.

    This intentionally mirrors the safer parts of the older MVP heuristic, but
    keeps the function isolated so it can be tested and reused without dragging
    the whole monolithic research implementation into the main backend.
    """
    q = (query or "").lower().strip()
    replacements = {
        " vs. ": " v. ",
        " versus ": " v. ",
        " v/s ": " v. ",
        " v/s. ": " v. ",
    }
    for old, new in replacements.items():
        q = q.replace(old, new)
    return q
