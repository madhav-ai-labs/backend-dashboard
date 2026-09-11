"""
Fuzzy template matching for Drafting Mode.

CHANGES vs original:
- The original `template_matcher.py` in Backend-main was a stub:
    def match_template(draft_type: str):
        return {"draft_type": draft_type, "template": "default"}
  It never actually matched anything — every draft_type resolved to "default"
  regardless of input.
- Now sources its template list from `templates_registry.py` (the real 20-type
  registry with full section/act-hint content, ported from MVP) so there is a
  single source of truth — this file only does matching, not data storage.

Public API (backward compatible):
    match_template(draft_type: str) -> dict   # kept, now does real work

New:
    resolve_template(draft_type: str) -> TemplateMatch
    is_acceptable(match: TemplateMatch) -> bool
    get_suggestions(draft_type: str, n: int = 3) -> list[dict]

⚠️ **`resolve_template()` always returns a key when TEMPLATES is non-empty.**
The fuzzy branch picks the best scoring template no matter how poor the score,
so a falsy `template_key` means only that the input was empty. The threshold is
advisory data on the result, and the CALLER decides -- use `is_acceptable()`.

That distinction was the whole bug. `generate_draft` used to check only
`if not match.template_key`, so `bail_interim` silently resolved to Counter-Claim
at 0.48 confidence and a lawyer got the wrong document with no error anywhere.
"""

from __future__ import annotations

from dataclasses import dataclass
from difflib import SequenceMatcher, get_close_matches
from typing import Optional

from Backend.drafting.templates_registry import ALIASES, TEMPLATES

_FUZZY_ACCEPT_THRESHOLD = 0.6


@dataclass
class TemplateMatch:
    template_key: Optional[str]
    title: Optional[str]
    confidence: float
    method: str  # "exact" | "alias" | "fuzzy" | "fuzzy_below_threshold" | "no_match"


def _normalize(value: str) -> str:
    return (value or "").strip().lower().replace(" ", "_").replace("-", "_")


def _title(key: str) -> str:
    return TEMPLATES[key]["title"]


def resolve_template(draft_type: str) -> TemplateMatch:
    query = _normalize(draft_type)
    if not query:
        return TemplateMatch(None, None, 0.0, "no_match")

    if query in TEMPLATES:
        return TemplateMatch(query, _title(query), 1.0, "exact")

    alias_key = ALIASES.get(query)
    if alias_key:
        return TemplateMatch(alias_key, _title(alias_key), 0.95, "alias")

    best_key, best_score = None, 0.0
    query_readable = draft_type.strip().lower()
    for key, tmpl in TEMPLATES.items():
        score = max(
            SequenceMatcher(None, query_readable, key.replace("_", " ")).ratio(),
            SequenceMatcher(None, query_readable, tmpl["title"].lower()).ratio(),
        )
        if score > best_score:
            best_key, best_score = key, score

    if best_key is None:
        return TemplateMatch(None, None, 0.0, "no_match")
    method = "fuzzy" if best_score >= _FUZZY_ACCEPT_THRESHOLD else "fuzzy_below_threshold"
    return TemplateMatch(best_key, _title(best_key), round(best_score, 3), method)


def is_acceptable(match: TemplateMatch) -> bool:
    """Whether a resolution is good enough to draft from.

    Exact and alias hits always are. A fuzzy hit must clear the threshold --
    below it the match is noise, and drafting from noise produces a confidently
    wrong legal document, which is worse than a 400.
    """
    if not match.template_key:
        return False
    if match.method in {"exact", "alias"}:
        return True
    return match.confidence >= _FUZZY_ACCEPT_THRESHOLD


def get_suggestions(draft_type: str, n: int = 3) -> list[dict]:
    query_readable = draft_type.strip().lower()
    options = list(TEMPLATES.keys()) + [t["title"] for t in TEMPLATES.values()]
    close = get_close_matches(query_readable, [o.lower() for o in options], n=n, cutoff=0.3)

    seen: set[str] = set()
    suggestions: list[dict] = []
    for match in close:
        key = next((k for k in TEMPLATES if k.lower() == match or TEMPLATES[k]["title"].lower() == match), None)
        if not key or key in seen:
            continue
        seen.add(key)
        score = SequenceMatcher(None, query_readable, match).ratio()
        suggestions.append({"template": key, "title": _title(key), "score": round(score, 3)})

    return sorted(suggestions, key=lambda s: s["score"], reverse=True)[:n]


def match_template(draft_type: str) -> dict:
    """Backward-compatible entry point (previously always returned 'default')."""
    result = resolve_template(draft_type)
    return {
        "draft_type": draft_type,
        "template": result.template_key or "default",
        "title": result.title,
        "confidence": result.confidence,
        "method": result.method,
        "suggestions": get_suggestions(draft_type) if result.method in {"no_match", "fuzzy_below_threshold"} else [],
    }
