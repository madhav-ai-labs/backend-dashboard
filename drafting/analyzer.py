from __future__ import annotations

import re
from typing import Any

from Backend.drafting.templates_registry import TEMPLATES
from Backend.drafting.template_matcher import is_acceptable, resolve_template

# Citations a draft might rely on, in the forms Indian judgments use.
#
# No leading \b: a word boundary cannot match before "(", so anchoring the whole
# pattern that way silently dropped every "(1980) 2 SCC 565" style citation —
# the most common form of all.
_CITATION_RE = re.compile(
    r"(?:\(\d{4}\)\s*\d+\s*[A-Z]{2,5}\s*\d+"
    r"|\bAIR\s+\d{4}\s+[A-Z]{2,4}\s+\d+"
    r"|\b\d{4}\s+INSC\s+\d+"
    r"|\b\d{4}\s+SCC\s+(?:OnLine\s+)?[A-Z]{0,4}\s*\d+)\b"
)

# Annexures now live on the template itself (`templates_registry`), not in a
# second dict here. They were maintained separately, so a template could declare
# sections in one file and annexures in another and the two could disagree —
# and eight of the twenty-two templates simply had no annexure list at all.
#
# Absence is still a prompt, not a verdict: the lawyer decides what is filed,
# and this only flags what the draft never mentions.


def _mentions(text: str, phrase: str) -> bool:
    """Word-boundary match, so 'fir' does not hit 'first' or 'confirmed'."""
    return re.search(rf"\b{re.escape(phrase)}\b", text, re.IGNORECASE) is not None


def analyze_draft(draft: str, draft_type: str | None = None) -> list[dict[str, Any]]:
    """
    Review a draft and return the insight cards the Drafting Studio renders.

    Deliberately **rules-first**: every check here is deterministic and runs with
    no LLM, so the panel is useful before any model is installed. LLM-authored
    clause rewrites can be appended later behind this same response shape
    (`kind` is `clause` | `precedent` | `missing`).
    """
    insights: list[dict[str, Any]] = []
    text = draft or ""
    if not text.strip():
        return insights

    lowered = text.lower()
    # A weak fuzzy match is worse than no match here: it would check the draft
    # against another document's section list and report every one of them as
    # missing. No template simply means no template-derived cards.
    match = resolve_template(draft_type) if draft_type else None
    template_key = match.template_key if (match and is_acceptable(match)) else None
    template = TEMPLATES.get(template_key or "", {})

    # 1. Mandatory sections the template declares but the draft never mentions.
    missing_sections = [
        section
        for section in (template.get("sections") or [])
        if not _mentions(lowered, str(section).lower())
    ]
    for section in missing_sections[:4]:
        insights.append(
            {
                "id": f"missing-section-{re.sub(r'[^a-z0-9]+', '-', str(section).lower())}",
                "kind": "missing",
                "title": f"Section not found: {section}",
                "body": (
                    f"The {template.get('title', 'selected')} template expects a "
                    f"“{section}” section. Nothing in the draft matches it."
                ),
            }
        )

    # 2. Annexures typically filed with this kind of pleading.
    missing_annexures = [
        item
        for item in (template.get("annexures") or [])
        if not _mentions(lowered, item.lower())
    ]
    if missing_annexures:
        insights.append(
            {
                "id": "missing-annexures",
                "kind": "missing",
                "title": "Annexures not referenced",
                "body": (
                    "The draft does not mention: "
                    + ", ".join(missing_annexures)
                    + ". Confirm these are filed or deliberately omitted."
                ),
                "items": missing_annexures,
            }
        )

    # 3. Authorities relied on — flagged so they get verified before filing.
    citations = sorted(set(_CITATION_RE.findall(text)))
    if citations:
        insights.append(
            {
                "id": "precedent-check",
                "kind": "precedent",
                "title": f"{len(citations)} authorit{'y' if len(citations) == 1 else 'ies'} cited",
                "body": (
                    "Verify each is still good law before filing: "
                    + ", ".join(citations[:6])
                    + ("…" if len(citations) > 6 else "")
                ),
                "items": citations[:6],
            }
        )
    elif len(text.split()) > 120:
        # A substantial pleading with no authority at all is worth querying.
        insights.append(
            {
                "id": "precedent-none",
                "kind": "precedent",
                "title": "No authorities cited",
                "body": "This draft relies on no reported decision. Consider adding supporting authority.",
            }
        )

    # 4. Placeholders left in the body.
    placeholders = sorted(set(re.findall(r"[<\[]{1,2}\s*[A-Za-z ._-]{3,40}\s*[>\]]{1,2}", text)))
    if placeholders:
        insights.append(
            {
                "id": "clause-placeholders",
                "kind": "clause",
                "title": f"{len(placeholders)} placeholder{'' if len(placeholders) == 1 else 's'} left in the draft",
                "body": "Fill these before filing: " + ", ".join(placeholders[:6]),
                "items": placeholders[:6],
            }
        )

    return insights
