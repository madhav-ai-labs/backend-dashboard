from __future__ import annotations

import json
import logging
import re
from typing import Generator

from fastapi import APIRouter, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from Backend.db import fetch_one
from Backend.models import SearchFilters
from Backend.rag.answer_generator import generate_answer
from Backend.rag.context_builder import build_context_pack
from Backend.rag.hallucination_guard import guard_answer
from Backend.rag.verification_report import build_verification_report
from Backend.research.service import run_research
from Backend.security.errors import report
from Backend.llm.adapter import STYLE_PRESETS, stream_llm_answer
from Backend.utils.sanitize import mask_case_uid_in_text, mask_case_uids

router = APIRouter(prefix="/rag", tags=["RAG Guardrails"])
log = logging.getLogger("madhav.rag")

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


# The nine facet instructions that lived here now live in
# `Backend/research/presets.py`, where they sit beside each preset's retrieval
# vocabulary. Keeping the objective and the retrieval strategy in one place is
# what stopped all nine facets from retrieving identical evidence.


@router.post("/answer")
def answer(payload: RagRequest, request: Request):
    """Corpus-wide RAG, and a compatibility alias for Research Mode.

    A request carrying `case_uid` is a Research Mode request in everything but
    name -- one identified judgment, one preset. Those are delegated to Research
    Mode's pipeline, so there is exactly one case-scoped retrieval implementation
    rather than two that drift apart. `facet` maps to `preset`.

    Requests without a `case_uid` are broad corpus questions.

    Runs as a `rag.answer` job through the Request Manager (admission, quotas,
    audit, provenance); the response body is unchanged.
    """
    from Backend.orchestration import request_manager as rm

    if not rm.enforced():
        return _legacy_answer(payload)
    _, outcome = rm.run("rag.answer", payload.model_dump(mode="json"), idempotency_key=rm.idempotency_key_from(request))
    return outcome.get("result") if outcome.get("result") is not None else outcome


def reshape_research(result: dict) -> dict:
    """A Research Mode result, in this endpoint's response contract."""
    return {
        "query": result["query"],
        "answer": result["answer"],
        "evidence": result["evidence"],
        "semantic_chunks": [],
        "verification": result["verification"],
        "search_diagnostics": result.get("diagnostics"),
    }


def corpus_answer(payload: RagRequest) -> dict:
    """The corpus-wide pipeline: context pack, generation, guard, report."""
    try:
        evidence_payload = build_context_pack(
            payload.query,
            filters=payload.filters,
            limit=payload.limit,
            include_semantic=True,
        )
    except Exception as exc:
        evidence_payload = {
            "query": payload.query,
            "evidence": [],
            "semantic_chunks": [],
            "search": {"results": [], "diagnostics": {"build_evidence_error": "failed"}},
        }
        report(log, exc, "evidence build")

    evidence = evidence_payload["evidence"]
    draft = generate_answer(payload.query, evidence, style=payload.style)
    guarded = guard_answer(draft, evidence)
    # Not named `report`: that is the error reporter imported above, and a
    # local of the same name would make the handler at the top of this
    # function fail on the one path it exists for.
    verification = build_verification_report(guarded["answer"], evidence, guarded=guarded)

    # On the way out: a UUID is masked wherever it sits in prose (the query, the
    # answer, evidence text). Each evidence item keeps its `case_uid` field, which
    # is what lets a cited source be opened (`utils/sanitize.py`).
    return {
        "query": mask_case_uid_in_text(payload.query or ""),
        "answer": mask_case_uid_in_text(guarded["answer"]),
        "evidence": mask_case_uids(evidence),
        "semantic_chunks": mask_case_uids(evidence_payload.get("semantic_chunks", [])),
        "verification": mask_case_uids(verification),
        "search_diagnostics": evidence_payload["search"].get("diagnostics"),
    }


def _legacy_answer(payload: RagRequest) -> dict:
    """ORCHESTRATION_ENFORCED=false only: the pre-orchestration direct path."""
    if payload.case_uid:
        # ⚠️ Never archived. The paragraph-analysis note calls this alias with one
        # paragraph's text as the query and `facet: key-points`; archiving it would
        # store one paragraph's note as the whole judgment's Key Points.
        return reshape_research(run_research(payload.query, case_uid=payload.case_uid, preset_id=payload.facet,
                                             limit=payload.limit, use_archive=False))
    return corpus_answer(payload)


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

#: The styles whose streamed answer is the nine-part research brief.
_SECTIONED_STYLES = frozenset({"research", "brief", "case_analysis"})
#: The name of the one section every other style's answer arrives under.
_SINGLE_SECTION = "Answer"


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


def stream_frames(payload: RagRequest):
    """The streamed answer as (event, data) pairs, in order. Nine sections for
    the research styles; one section, "Answer", for every other style:

      meta     {"query": ..., "sections": [...]}
      token    {"section": <name or None>, "content": <incremental text>}  (repeated)
      section  {"section": <n>, "content": <full text for that section>}   (once per section, in order)
      done     {"status": "complete"}
    """
    try:
        evidence_payload = build_context_pack(payload.query, filters=payload.filters, limit=payload.limit, include_semantic=True)
    except Exception as exc:
        evidence_payload = {"query": payload.query, "evidence": [], "semantic_chunks": [], "search": {"results": [], "diagnostics": {"build_evidence_error": "failed"}}}
        report(log, exc, "evidence build")

    evidence = evidence_payload.get("evidence", [])
    # The nine-part brief is what the *research* styles are. Any other style
    # (study, simplify, notes, …) used to be handed the same nine headings
    # whatever it had asked for, so a request for a plain explanation came back
    # as Key Points / Judgements / Quick Brief. Those now get one answer, under
    # their own style's instructions, as a single section.
    # A style the adapter does not know is answered as research, so it is one too.
    style = (payload.style or "").strip().lower()
    sectioned = style in _SECTIONED_STYLES or style not in STYLE_PRESETS
    ordered = _ordered_sections() if sectioned else [_SINGLE_SECTION]

    section_list_text = "\n".join(f"- {s}" for s in ordered)
    combined_query = (
        "Produce a complete structured research answer for the user query below, broken into "
        "the following sections, IN THIS ORDER. Start each section with a markdown heading in "
        f"the exact form `## <Section Name>` on its own line:\n{section_list_text}\n\n"
        "Use only the evidence provided. If no material exists for a section, state that "
        "explicitly under that section's heading rather than skipping it.\n\n"
        f"User query: {payload.query}"
    ) if sectioned else payload.query

    yield "meta", {"query": mask_case_uid_in_text(payload.query or ""), "sections": ordered}

    full_text = ""
    matches_seen = 0
    current_section: str | None = None if sectioned else _SINGLE_SECTION

    try:
        for token in stream_llm_answer(combined_query, evidence, style=payload.style):
            full_text += token
            yield "token", {"section": current_section, "content": mask_case_uid_in_text(token)}
            if not sectioned:
                # Headings in this answer are the model's own (study notes use
                # them); they are part of the one answer, not section breaks.
                continue

            matches = list(_HEADING_RE.finditer(full_text))
            if len(matches) > matches_seen:
                for idx in range(matches_seen, len(matches)):
                    m = matches[idx]
                    if idx > 0:
                        prev = matches[idx - 1]
                        yield "section", {"section": prev.group(1).strip(),
                                          "content": mask_case_uid_in_text(full_text[prev.end():m.start()].strip())}
                matches_seen = len(matches)
                current_section = matches[-1].group(1).strip()
    except Exception as exc:
        # A cancel or a deadline is the job's business, not a section's content.
        if type(exc).__name__ == "JobCancelled" or getattr(exc, "code", None) in ("timeout", "cancelled"):
            raise
        failed = report(log, exc, "sectioned answer")
        yield "section", {"section": current_section or "Answer",
                          "content": f"(generation failed — reference {failed.get('reference', 'unavailable')})"}
        yield "done", {"status": "error"}
        return

    matches = list(_HEADING_RE.finditer(full_text)) if sectioned else []
    if matches:
        last = matches[-1]
        yield "section", {"section": last.group(1).strip(), "content": mask_case_uid_in_text(full_text[last.end():].strip())}
    elif full_text.strip():
        # One section: a style that is not the nine-part brief, or a model that
        # did not use the section headers — never silently dropped content.
        yield "section", {"section": _SINGLE_SECTION, "content": mask_case_uid_in_text(full_text.strip())}

    yield "done", {"status": "complete"}


@router.post("/answer/stream")
def answer_stream(payload: RagRequest, request: Request):
    """Stream sectioned LLM output as Server-Sent Events (SSE).

    Emits, in order: `meta` (now also carrying `job_id`), `token` (repeated),
    `section` (once per section), `done`. Runs as a `rag.answer_stream` job; a
    dropped connection is only a closed view — `GET /jobs/{job_id}/events`
    replays the sections and follows the rest.
    """
    from Backend.orchestration import request_manager as rm

    if not rm.enforced():
        return StreamingResponse(_legacy_stream(payload), media_type="text/event-stream")
    handle = rm.submit("rag.answer_stream", payload.model_dump(mode="json"), idempotency_key=rm.idempotency_key_from(request))
    return rm.sse_response(rm.stream(handle))


def _legacy_stream(payload: RagRequest) -> Generator[str, None, None]:
    """ORCHESTRATION_ENFORCED=false only."""
    for event, data in stream_frames(payload):
        yield f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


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
