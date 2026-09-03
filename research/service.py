"""Research Mode orchestration -- the doc's section 10 pipeline, end to end.

    user query
        -> case resolution (exact, metadata-based -- never vector similarity)
        -> case-scoped preset retrieval
        -> context construction
        -> LLM
        -> guarded, cited answer

Case resolution is deliberately NOT rebuilt here. `search/research_search_service.py`
already resolves by citation, party, fuzzy title, learned alias and query
mapping, and the UI lets the user pick from the ranked candidates -- which is
exactly what doc section 9 prescribes ("If multiple cases match ... ask the user
to select the correct case"). This module calls that service and returns
candidates; it never lets similarity decide identity (rule 7).
"""
from __future__ import annotations

import logging
from typing import Any

from Backend.config import get_settings
from Backend.llm.adapter import generate_llm_completion
from Backend.rag.context_builder import _load_case_context
from Backend.rag.hallucination_guard import guard_answer
from Backend.rag.verification_report import build_verification_report
from Backend.research import context as context_builder
from Backend.research.presets import Preset, resolve as resolve_preset
from Backend.research.retrieval import retrieve_evidence
from Backend.utils.sanitize import mask_case_uid_in_text, remove_case_uid_recursive

log = logging.getLogger("madhav.research")


class UnknownPreset(ValueError):
    """An unrecognised preset id. A 422, not a silent fallback to a default."""


def resolve_case_candidates(query: str, *, limit: int = 8) -> list[dict[str, Any]]:
    """Ranked candidate judgments for a free-text query (doc section 9).

    Returned for the user to choose from. Deliberately a list, never a single
    auto-selected case: picking the wrong judgment and then answering
    confidently about it is the worst failure this system can have.
    """
    from Backend.search.research_search_service import search as run_search

    try:
        payload = run_search(query, None, mode="research", limit=limit, include_paragraphs=False)
    except Exception as exc:
        log.warning("Case resolution failed for %r: %s", query, exc)
        return []

    candidates: list[dict[str, Any]] = []
    for row in payload.get("results", []):
        if not row.get("case_uid"):
            continue
        candidates.append(
            {
                "case_uid": row.get("case_uid"),
                "case_title": row.get("case_title"),
                "court_name": row.get("court_name"),
                "judgment_year": row.get("judgment_year"),
                "citation": row.get("primary_citation") or row.get("neutral_citation"),
                "score": row.get("score"),
                "match_type": row.get("match_type"),
            }
        )
    return candidates


def _generate(prompt: str, preset: Preset | None) -> tuple[str, str | None]:
    """Run the model. Returns (answer, error) -- an unreachable model is not fatal."""
    settings = get_settings()
    if not settings.enable_llm:
        return ("", "llm_disabled")
    try:
        # A raw completion: the prompt is already the full evidence package, so
        # re-wrapping it in generate_llm_answer's "Query: ... Evidence: ..."
        # template would duplicate the evidence and dilute the preset rules.
        return (generate_llm_completion(prompt, style="research_preset"), None)
    except Exception as exc:
        log.warning("Research generation failed: %s", exc)
        return ("", str(exc))


def run_research(
    query: str,
    *,
    case_uid: str | None = None,
    preset_id: str | None = None,
    limit: int = 10,
) -> dict[str, Any]:
    """One research request. See the module docstring for the pipeline."""
    preset = resolve_preset(preset_id)
    if preset_id and not preset:
        raise UnknownPreset(preset_id)

    # --- No case yet: resolve, and let the user choose (doc section 9) ------
    if not case_uid:
        candidates = resolve_case_candidates(query)
        return {
            "query": mask_case_uid_in_text(query),
            "preset": preset.id if preset else None,
            "status": "needs_case_selection",
            "answer": "",
            # Candidates keep their `case_uid`: it is the identifier the user is
            # choosing between, and the frontend needs it to open the case.
            "candidates": candidates,
            "evidence": [],
            "verification": None,
        }

    case_context = _load_case_context(case_uid)
    if not case_context:
        return _insufficient(
            query, preset, "The selected case could not be resolved.", case_uid
        )

    # --- Retrieve, case-scoped and preset-specific --------------------------
    retrieved = retrieve_evidence(case_uid, query, preset, limit=limit)
    passages = retrieved["passages"]
    diagnostics = retrieved["diagnostics"]

    if not passages:
        return _insufficient(
            query,
            preset,
            diagnostics.get("reason") or "No source material was retrieved for this case.",
            case_uid,
            diagnostics=diagnostics,
        )

    evidence = context_builder.build_evidence(case_uid, passages, case_context)
    prompt = context_builder.build_prompt(query, preset, evidence, case_context)

    answer, error = _generate(prompt, preset)
    if not answer.strip():
        # Rule 12: an unavailable model is an explicit insufficiency, never an
        # invented answer. The evidence still goes back so the UI can show the
        # retrieved passages and the citation trail.
        return _insufficient(
            query,
            preset,
            "The analysis model is unavailable, so no grounded answer was generated."
            if error != "llm_disabled"
            else "Answer generation is disabled on this backend.",
            case_uid,
            evidence=evidence,
            diagnostics={**diagnostics, "llm_error": error},
        )

    guarded = guard_answer(answer, evidence, expected_case_uid=case_uid)
    report = build_verification_report(guarded["answer"], evidence, expected_case_uid=case_uid)

    return {
        "query": mask_case_uid_in_text(query),
        "preset": preset.id if preset else None,
        "status": "ok" if guarded["allowed"] else "insufficient_evidence",
        "answer": mask_case_uid_in_text(guarded["answer"]),
        "evidence": remove_case_uid_recursive(evidence),
        "verification": remove_case_uid_recursive(report),
        "candidates": [],
        "diagnostics": diagnostics,
    }


def _insufficient(
    query: str,
    preset: Preset | None,
    reason: str,
    case_uid: str,
    *,
    evidence: list[dict[str, Any]] | None = None,
    diagnostics: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Doc rule 12 -- say so, explicitly, rather than answering anyway."""
    return {
        "query": mask_case_uid_in_text(query),
        "preset": preset.id if preset else None,
        "status": "insufficient_evidence",
        "answer": "",
        "evidence": remove_case_uid_recursive(evidence or []),
        "verification": {
            "verification_status": "insufficient_evidence",
            "unsupported_claims": [reason],
        },
        "candidates": [],
        "diagnostics": diagnostics or {"case_uid": case_uid, "reason": reason},
    }
