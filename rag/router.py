from __future__ import annotations

import json
import re
from typing import Generator

from fastapi import APIRouter
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from Backend.db import fetch_one
from Backend.models import SearchFilters
from Backend.rag.answer_generator import generate_answer
from Backend.rag.context_builder import build_context_pack
from Backend.rag.hallucination_guard import guard_answer
from Backend.rag.verification_report import build_verification_report
from Backend.llm.adapter import stream_llm_answer
from Backend.utils.sanitize import mask_case_uid_in_text, remove_case_uid_recursive

router = APIRouter(prefix="/rag", tags=["RAG Guardrails"])

"""
CHANGES vs original (this file):

- `/rag/answer` is unchanged in behavior. It now benefits automatically from
  the N+1-query fix in context_builder.py and the tuned generation options in
  llm/adapter.py, with no code changes needed here.

- `/rag/answer/stream` was doing 9 separate full blocking LLM calls (one per
  output section: Key Points, Judgements, Quick Brief, ...), each rebuilding
  the entire evidence block from scratch. That's 9x the token cost and 9x the
  sequential round-trip latency of a single call, and each carried the full
  LLM_TIMEOUT_SECONDS as its own risk window.

  This version makes ONE real streaming call, asking the model to produce all
  sections in order using `## Section Name` headers, and detects section
  boundaries as tokens arrive. It emits the same `section` events as before
  (so existing frontend consumers that only listen for `section`/`done` keep
  working unchanged), plus new `token` events carrying live incremental text
  for anyone who wants real token-by-token UI updates. If the model doesn't
  produce headers for some reason, the whole answer is emitted as a single
  `section` event as a safe fallback rather than silently dropping content.
"""


class RagRequest(BaseModel):
    query: str
    filters: SearchFilters | None = None
    limit: int = 12
    style: str = "research"
    # Set by Case Intelligence. It binds retrieval and verification to the
    # selected case rather than treating the case as free-text in a query.
    case_uid: str | None = None
    facet: str | None = None


_FACET_INSTRUCTIONS = {
    "key-points": "Use at most four bullets and 110 words total. State material facts, procedural step, and final disposition using source-near language.",
    "judgements": "Use at most three bullets and 100 words total. State only the court's holding, order, and reasons expressly recorded. Do not invent a ratio.",
    "quick-brief": "Use at most 110 words total. Provide Issue, What happened, Order, and Practical effect as short labelled lines.",
    "legal-test": "Use at most 90 words. Identify any legal test, statutory standard, or principle expressly applied. If none is stated, say so.",
    "arguments": "Use at most four bullets and 110 words total. Separate submissions made for the petitioner and respondents only if recorded.",
    "weakness": "Use at most three bullets and 90 words total. Identify only limitations visible in this record; do not speculate.",
    "strategy": "Use at most three bullets and 100 words total. State only next procedural steps supported by the order or record; do not give unsupported advice.",
    "fact-vs-law": "Use at most 110 words. Separate recorded facts/procedural facts from legal issues or reasoning. Mark an absent category as not stated.",
    "citations": "Use at most six bullets and 100 words total. List only authorities, statutes, or case numbers actually cited in the supplied paragraphs.",
}


def _case_analysis_query(query: str, facet: str | None, evidence: list[dict]) -> str:
    """Give the model a lawyer-facing task without exposing a database UID."""
    first = evidence[0] if evidence else {}
    case_name = first.get("case_title") or "Selected case"
    case_number = first.get("citation") or "case number not available"
    instruction = _FACET_INSTRUCTIONS.get(facet or "", query)
    return (
        f"Selected case: {case_name} ({case_number}).\n"
        f"Requested analysis: {instruction}\n"
        "Use only the supplied case paragraphs. Cite every conclusion with [E#]."
    )


@router.post("/answer")
def answer(payload: RagRequest):
    case_uid = getattr(payload, "case_uid", None)
    try:
        evidence_payload = build_context_pack(
            payload.query,
            filters=payload.filters,
            limit=payload.limit,
            include_semantic=True,
            selected_case_uid=case_uid,
        )
    except Exception as exc:
        evidence_payload = {
            "query": payload.query,
            "evidence": [],
            "semantic_chunks": [],
            "search": {"results": [], "diagnostics": {"build_evidence_error": str(exc)}},
        }

    evidence = evidence_payload["evidence"]
    analysis_query = _case_analysis_query(payload.query, getattr(payload, "facet", None), evidence) if case_uid else payload.query
    analysis_style = "case_analysis" if case_uid else payload.style
    draft = generate_answer(analysis_query, evidence, style=analysis_style)
    guarded = guard_answer(draft, evidence, expected_case_uid=case_uid)
    report = build_verification_report(guarded["answer"], evidence, expected_case_uid=case_uid)

    # Sanitize outputs for frontend: mask any visible case UIDs in the query and remove `case_uid` keys from
    # evidence/semantic chunks/verification structures so internal UIDs are not exposed to users.
    safe_query = mask_case_uid_in_text(payload.query or "")
    safe_evidence = remove_case_uid_recursive(evidence)
    safe_semantic = remove_case_uid_recursive(evidence_payload.get("semantic_chunks", []))
    safe_report = remove_case_uid_recursive(report)

    return {
        "query": safe_query,
        "answer": mask_case_uid_in_text(guarded["answer"]),
        "evidence": safe_evidence,
        "semantic_chunks": safe_semantic,
        "verification": safe_report,
        "search_diagnostics": evidence_payload["search"].get("diagnostics"),
    }


_BASE_SECTIONS = [
    "Key Points",
    "Judgements",
    "Quick Brief",
    "Legal Test",
    "Arguments",
    "Weakness",
    "Strategy",
    "Fact vs Law",
    "Citations",
]

_HEADING_RE = re.compile(r"(?m)^##\s+(.+?)\s*$")


def _ordered_sections() -> list[str]:
    sections: list[str] = []
    for s in _BASE_SECTIONS:
        sections.append(s)
        if s == "Arguments":
            if "Citations" not in sections and "Citations" in _BASE_SECTIONS:
                sections.append("Citations")
            if "Weakness" not in sections and "Weakness" in _BASE_SECTIONS:
                sections.append("Weakness")
    seen = set()
    ordered = []
    for s in sections:
        if s not in seen:
            ordered.append(s)
            seen.add(s)
    return ordered


@router.post("/answer/stream")
def answer_stream(payload: RagRequest):
    """Stream sectioned LLM output as Server-Sent Events (SSE).

    Emits, in order:
      event: meta    -> {"query": ..., "sections": [...]}
      event: token    -> {"section": <name or None>, "content": <incremental text>}  (repeated)
      event: section  -> {"section": <n>, "content": <full text for that section>}   (once per section, in order)
      event: done     -> {"status": "complete"}
    """
    try:
        evidence_payload = build_context_pack(payload.query, filters=payload.filters, limit=payload.limit, include_semantic=True)
    except Exception as exc:
        evidence_payload = {"query": payload.query, "evidence": [], "semantic_chunks": [], "search": {"results": [], "diagnostics": {"build_evidence_error": str(exc)}}}

    evidence = evidence_payload.get("evidence", [])
    ordered = _ordered_sections()

    section_list_text = "\n".join(f"- {s}" for s in ordered)
    combined_query = (
        "Produce a complete structured research answer for the user query below, broken into "
        "the following sections, IN THIS ORDER. Start each section with a markdown heading in "
        f"the exact form `## <Section Name>` on its own line:\n{section_list_text}\n\n"
        "Use only the evidence provided. If no material exists for a section, state that "
        "explicitly under that section's heading rather than skipping it.\n\n"
        f"User query: {payload.query}"
    )

    def event_stream() -> Generator[str, None, None]:
        safe_query = mask_case_uid_in_text(payload.query or "")
        yield f"event: meta\ndata: {json.dumps({'query': safe_query, 'sections': ordered})}\n\n"

        full_text = ""
        matches_seen = 0
        current_section: str | None = None

        try:
            for token in stream_llm_answer(combined_query, evidence, style=payload.style):
                safe_token = mask_case_uid_in_text(token)
                full_text += token
                yield f"event: token\ndata: {json.dumps({'section': current_section, 'content': safe_token}, ensure_ascii=False)}\n\n"

                matches = list(_HEADING_RE.finditer(full_text))
                if len(matches) > matches_seen:
                    for idx in range(matches_seen, len(matches)):
                        m = matches[idx]
                        if idx > 0:
                            prev = matches[idx - 1]
                            prev_name = prev.group(1).strip()
                            prev_content = mask_case_uid_in_text(full_text[prev.end():m.start()].strip())
                            yield f"event: section\ndata: {json.dumps({'section': prev_name, 'content': prev_content}, ensure_ascii=False)}\n\n"
                    matches_seen = len(matches)
                    current_section = matches[-1].group(1).strip()
        except Exception as exc:
            yield f"event: section\ndata: {json.dumps({'section': current_section or 'Answer', 'content': f'(generation failed: {exc})'}, ensure_ascii=False)}\n\n"
            yield f"event: done\ndata: {json.dumps({'status': 'error'})}\n\n"
            return

        matches = list(_HEADING_RE.finditer(full_text))
        if matches:
            last = matches[-1]
            last_name = last.group(1).strip()
            last_content = mask_case_uid_in_text(full_text[last.end():].strip())
            yield f"event: section\ndata: {json.dumps({'section': last_name, 'content': last_content}, ensure_ascii=False)}\n\n"
        elif full_text.strip():
            # Model didn't use section headers — fall back to one combined section
            # rather than silently dropping the generated content.
            yield f"event: section\ndata: {json.dumps({'section': 'Answer', 'content': mask_case_uid_in_text(full_text.strip())}, ensure_ascii=False)}\n\n"

        yield f"event: done\ndata: {json.dumps({'status': 'complete'})}\n\n"

    return StreamingResponse(event_stream(), media_type="text/event-stream")


@router.get("/citation")
def fetch_citation(case_uid: str | None = None, paragraph_id: int | None = None):
    """Fetch the paragraph text for a citation. Prefer `paragraph_id`; `case_uid` is optional."""
    if paragraph_id is None:
        return {"error": "paragraph_id is required"}

    row = fetch_one(
        """
        SELECT id AS paragraph_id, paragraph_uid, paragraph_number, para_text, clean_text, para_type, section_heading
        FROM legal_paragraphs
        WHERE id = %s
        LIMIT 1
        """,
        [paragraph_id],
    )
    if not row:
        return {"error": "not_found", "paragraph_id": paragraph_id}
    # Paragraph rows do not include case_uid here; return as-is but mask any UID in text fields
    safe_row = dict(row)
    if safe_row.get("para_text"):
        safe_row["para_text"] = mask_case_uid_in_text(safe_row["para_text"])
    if safe_row.get("clean_text"):
        safe_row["clean_text"] = mask_case_uid_in_text(safe_row["clean_text"])
    return {"paragraph": safe_row}
