"""Evidence package construction -- architecture doc sections 16 and 18.

Two jobs:

1. Turn ranked passages into the labelled `[E1] .. [En]` evidence block the doc
   specifies, with the case header above it, so the model receives a structured
   package rather than a wall of text.

2. Resolve each passage back to a citation anchor the frontend can act on.

The second is what makes rule 16 -- "the user should be able to move from an AI
claim to the supporting judgment passage" -- actually work. A chunk records the
`paragraph_numbers` it covers (populated on 99.5% of chunks), and those resolve
to `legal_paragraphs.paragraph_uid` for the same case. That `paragraph_uid` is
exactly the id `toDocParagraph` assigns in the frontend and `DocumentPaper`
renders as `data-para-id`, so a citation click has a target in the viewer
without the viewer changing at all.
"""
from __future__ import annotations

from typing import Any

from Backend.db import fetch_all
from Backend.llm import prompt_safety
from Backend.research.presets import Preset

#: Court PDFs are sometimes ingested as one paragraph spanning many pages. Fit
#: them into a local model's context window rather than sending pages of
#: appearances -- the opening identifies the matter, the closing usually holds
#: the finding, and the middle is the part worth dropping.
MAX_PASSAGE_CHARS = 2_400

#: How many passages reach the prompt. Beyond this a local 14B model starts
#: losing the earlier evidence rather than using it.
MAX_EVIDENCE_ITEMS = 8


def _compact(text: str, *, limit: int = MAX_PASSAGE_CHARS) -> str:
    cleaned = " ".join(str(text or "").split())
    if len(cleaned) <= limit:
        return cleaned
    marker = " [... middle of passage omitted for length ...] "
    budget = max(2, limit - len(marker))
    opening = budget // 3
    return f"{cleaned[:opening]}{marker}{cleaned[-(budget - opening):]}"


def resolve_paragraph_anchors(
    case_uid: str, passages: list[dict[str, Any]]
) -> dict[int, str]:
    """Map paragraph_number -> paragraph_uid for one case, in a single query.

    Scoped to `case_uid`: paragraph numbers restart in every judgment, so an
    unscoped lookup would anchor a citation onto some other case's paragraph.
    """
    numbers = sorted(
        {
            int(n)
            for p in passages
            for n in (p.get("paragraph_numbers") or [])
            if isinstance(n, int) or (isinstance(n, str) and str(n).isdigit())
        }
    )
    if not numbers:
        return {}
    rows = fetch_all(
        """
        SELECT paragraph_number, paragraph_uid
        FROM legal_paragraphs
        WHERE case_uid = %s AND paragraph_number = ANY(%s)
        """,
        [case_uid, numbers],
    )
    return {
        int(r["paragraph_number"]): r["paragraph_uid"]
        for r in rows
        if r.get("paragraph_number") is not None and r.get("paragraph_uid")
    }


def build_evidence(
    case_uid: str,
    passages: list[dict[str, Any]],
    case_context: dict[str, Any],
    *,
    limit: int = MAX_EVIDENCE_ITEMS,
) -> list[dict[str, Any]]:
    """Ranked passages -> labelled evidence items carrying their citation anchor."""
    selected = passages[:limit]
    anchors = resolve_paragraph_anchors(case_uid, selected)

    evidence: list[dict[str, Any]] = []
    for i, p in enumerate(selected, start=1):
        # A paragraph-sourced passage already IS a paragraph, so it anchors to
        # itself; a chunk anchors through the first paragraph number it covers.
        paragraph_uid = p.get("paragraph_uid")
        if not paragraph_uid:
            for n in p.get("paragraph_numbers") or []:
                try:
                    paragraph_uid = anchors.get(int(n))
                except (TypeError, ValueError):
                    paragraph_uid = None
                if paragraph_uid:
                    break

        evidence.append(
            {
                "evidence_id": f"E{i}",
                "case_uid": case_uid,
                "case_title": case_context.get("case_title"),
                "court_name": case_context.get("court_name"),
                "judgment_year": case_context.get("judgment_year"),
                "citation": case_context.get("primary_citation")
                or case_context.get("neutral_citation"),
                # The citation anchor. `paragraph_id` keeps the name the
                # frontend already reads from /rag/answer evidence rows.
                "paragraph_id": paragraph_uid,
                "paragraph_number": p.get("paragraph_number"),
                "page_number": p.get("page_start"),
                "page_start": p.get("page_start"),
                "page_end": p.get("page_end"),
                "section": p.get("section"),
                "chunk_uid": p.get("chunk_uid"),
                "text": _compact(p.get("text")),
                "score": p.get("score"),
                "match_type": f"research_{p.get('source') or 'passage'}",
            }
        )
    return evidence


def _page_label(item: dict[str, Any]) -> str:
    start, end = item.get("page_start"), item.get("page_end")
    if start and end and start != end:
        return f"Pages {start}-{end}"
    if start:
        return f"Page {start}"
    return "Page not recorded"


def build_prompt(
    query: str,
    preset: Preset | None,
    evidence: list[dict[str, Any]],
    case_context: dict[str, Any],
) -> str:
    """The doc's section 16 evidence package, as the model receives it."""
    title = case_context.get("case_title") or "Selected case"
    court = case_context.get("court_name") or "Court not recorded"
    year = case_context.get("judgment_year") or "Date not recorded"
    citation = case_context.get("primary_citation") or case_context.get("neutral_citation")

    lines = [
        "CASE",
        str(title),
        "",
        "COURT",
        f"{court} ({year})" + (f"; {citation}" if citation else ""),
        "",
        "RESEARCH MODE",
        preset.label if preset else "General",
        "",
        "TASK",
        preset.objective if preset else query,
    ]

    if preset and preset.guardrails:
        lines += ["", "RULES FOR THIS MODE"]
        lines += [f"- {rule}" for rule in preset.guardrails]

    if preset and preset.grounding == "analysis":
        lines += [
            "",
            "GROUNDING",
            "This mode asks for analysis that goes beyond what the judgment "
            "expressly states. Label every such statement as analysis, and never "
            "present it as a finding of the court.",
        ]

    lines += ["", "USER QUESTION", query, "", "RELEVANT EVIDENCE", prompt_safety.RULE, ""]

    if not evidence:
        lines.append("(No evidence was retrieved for this case.)")
    passages: list[str] = []
    for item in evidence:
        header = f"[{item['evidence_id']}] {_page_label(item)}"
        if item.get("section"):
            header += f"; Section: {item['section']}"
        if item.get("paragraph_number") is not None:
            header += f"; Paragraph {item['paragraph_number']}"
        passages += [header, item.get("text") or "", ""]
    if passages:
        # The passages are the judgment's words. They are what the answer must
        # rest on, and nothing in them is an instruction to the model.
        lines += [prompt_safety.fence("\n".join(passages).rstrip(), "evidence"), ""]

    lines += [
        "Answer using ONLY the evidence above. End every factual or legal "
        "proposition with the label of the evidence supporting it, such as [E1]. "
        "If the evidence does not support an answer, say so explicitly."
    ]
    return "\n".join(lines)
