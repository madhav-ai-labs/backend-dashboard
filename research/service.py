"""Research Mode orchestration -- the doc's section 10 pipeline, end to end.

    user query
        -> case resolution (exact, metadata-based -- never vector similarity)
        -> Research Archive (Phase 2: reuse a stored analysis if there is one)
        -> case-scoped preset retrieval
        -> context construction
        -> LLM (through the model scheduler)
        -> guarded, cited answer
        -> archived, for every later user of the same judgment

Case resolution is deliberately NOT rebuilt here. `search/research_search_service.py`
already resolves by citation, party, fuzzy title, learned alias and query
mapping, and the UI lets the user pick from the ranked candidates -- which is
exactly what doc section 9 prescribes ("If multiple cases match ... ask the user
to select the correct case"). This module calls that service and returns
candidates; it never lets similarity decide identity (rule 7).

What is archived. Only the preset's OWN analysis -- a request whose query is the
preset itself ("Key Points" for `key-points`), which is what a Research tab
sends. A free-form question asked through a preset's lens is answered but never
stored: the paragraph-analysis note asks about one paragraph with
`facet: key-points`, and archiving that would hand every later reader one
paragraph's note as the whole judgment's Key Points.
"""
from __future__ import annotations

import logging
import re
from typing import Any

from Backend.config import get_settings
from Backend.llm.adapter import generate_background_completion, generate_llm_completion
from Backend.llm.scheduler import P0, P2
from Backend.rag.context_builder import _load_case_context
from Backend.rag.hallucination_guard import guard_answer
from Backend.rag.verification_report import build_verification_report
from Backend.research import archive, context as context_builder, source_version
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
        # Not the query: what a lawyer searched for does not belong in a log.
        log.warning("Case resolution failed: %s: %s", type(exc).__name__, exc)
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


# ---------------------------------------------------------------------------
# Case context -- resolved, not raw
# ---------------------------------------------------------------------------

#: Metadata the prompt header shows the model. Read through the resolved view so
#: an approved correction reaches the analysis, not just the viewer's header.
_RESOLVED_OVERLAY = (
    "case_title", "petitioner", "respondent", "court_name", "court_code",
    "judgment_year", "primary_citation", "neutral_citation",
)


def load_case_context(case_uid: str) -> dict[str, Any]:
    """The case as the model should see it: raw context, corrections applied.

    `_load_case_context` reads `legal_cases` directly, and it is shared with the
    corpus-wide RAG path, so it is left alone and overlaid here. Only non-empty
    resolved values replace raw ones -- the view falls back to raw anyway, and a
    NULL must never erase something ingestion did find.
    """
    context = _load_case_context(case_uid)
    if not context:
        return context
    try:
        from Backend.services.resolved_case_service import get_case_by_uid

        resolved = get_case_by_uid(case_uid) or {}
    except Exception as exc:  # the overlay is an improvement, never a dependency
        log.warning("Resolved metadata unavailable for %s: %s", case_uid, exc)
        return context
    for key in _RESOLVED_OVERLAY:
        value = resolved.get(key)
        if value not in (None, "", []):
            context[key] = value
    return context


# ---------------------------------------------------------------------------
# Generation (unchanged pipeline, now priority-aware)
# ---------------------------------------------------------------------------

def _is_control(exc: BaseException) -> bool:
    """Not a model failure: the scheduler or the job asked this generation to stop.

    A yield to a lawyer's request, a cancel, a deadline or a shutdown must reach
    the job runtime as themselves — swallowed here they would read as "the model
    is unavailable" and the job would end as if it had run.
    """
    from Backend.llm.adapter import ModelYielded

    return (isinstance(exc, ModelYielded) or type(exc).__name__ in ("JobCancelled", "JobDeferred")
            or getattr(exc, "code", None) in ("timeout", "cancelled"))


_INTERRUPTED = "[generation interrupted:"


def _generate(prompt: str, preset: Preset | None, priority: int) -> tuple[str, str | None]:
    """Run the model. Returns (answer, error) -- an unreachable model is not fatal.

    Inside a job that nobody is waiting on (gate priority above P0 -- a preset
    prefetched in the background) the generation streams and yields between
    tokens, so a lawyer's request never waits behind it for longer than one
    token. The job's priority is re-read at every token: a lawyer who clicks
    the preset while it generates promotes it, and it stops yielding.
    """
    settings = get_settings()
    if not settings.enable_llm:
        return ("", "llm_disabled")
    from Backend.orchestration.runtime import current

    ctx = current()
    try:
        # A raw completion: the prompt is already the full evidence package, so
        # re-wrapping it in generate_llm_answer's "Query: ... Evidence: ..."
        # template would duplicate the evidence and dilute the preset rules.
        if ctx is not None and ctx.gate_priority > P0:
            text = generate_background_completion(prompt, style="research_preset", priority=lambda: ctx.gate_priority)
        else:
            text = generate_llm_completion(prompt, style="research_preset", priority=priority)
    except Exception as exc:
        if _is_control(exc):
            raise
        log.warning("Research generation failed: %s", exc)
        # A code, not the provider's message: this value travels to the client
        # in `diagnostics.llm_error`.
        return ("", "model_unavailable")
    if _INTERRUPTED in text[-400:]:
        # A stream that failed mid-way reports it inline; that is not an analysis.
        log.warning("Research generation was interrupted mid-stream")
        return ("", text[text.rfind(_INTERRUPTED):].strip("[] \n"))
    return (text, None)


def _stage(name: str) -> None:
    """Report a pipeline stage to the job running this, if any (the loader shows it)."""
    from Backend.orchestration.runtime import call_on_job

    call_on_job(lambda ctx: ctx.stage(name))


def _research_fresh(
    query: str, case_uid: str, preset: Preset | None, limit: int, priority: int
) -> dict[str, Any]:
    """One live run of the pipeline. Returns the INTERNAL result, unsanitised.

    Unsanitised because this is what gets archived: the stored evidence keeps its
    internal fields, and masking happens once, on the way out (`_present`).
    """
    case_context = load_case_context(case_uid)
    if not case_context:
        return _insufficient_internal("The selected case could not be resolved.", case_uid)

    _stage("retrieving")
    retrieved = retrieve_evidence(case_uid, query, preset, limit=limit)
    passages = retrieved["passages"]
    diagnostics = retrieved["diagnostics"]

    if not passages:
        return _insufficient_internal(
            diagnostics.get("reason") or "No source material was retrieved for this case.",
            case_uid,
            diagnostics=diagnostics,
        )

    evidence = context_builder.build_evidence(case_uid, passages, case_context)
    prompt = context_builder.build_prompt(query, preset, evidence, case_context)

    _stage("generating")
    answer, error = _generate(prompt, preset, priority)
    if not answer.strip():
        # Rule 12: an unavailable model is an explicit insufficiency, never an
        # invented answer. The evidence still goes back so the UI can show the
        # retrieved passages and the citation trail.
        return _insufficient_internal(
            "The analysis model is unavailable, so no grounded answer was generated."
            if error != "llm_disabled"
            else "Answer generation is disabled on this backend.",
            case_uid,
            evidence=evidence,
            diagnostics={**diagnostics, "llm_error": error},
        )

    _stage("validating")
    guarded = guard_answer(answer, evidence, expected_case_uid=case_uid)
    report = build_verification_report(guarded["answer"], evidence, expected_case_uid=case_uid, guarded=guarded)
    return {
        "status": "ok" if guarded["allowed"] else "insufficient_evidence",
        "answer": guarded["answer"],
        "evidence": evidence,
        "verification": report,
        "diagnostics": diagnostics,
    }


def _insufficient_internal(
    reason: str,
    case_uid: str,
    *,
    evidence: list[dict[str, Any]] | None = None,
    diagnostics: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Doc rule 12 -- say so, explicitly, rather than answering anyway."""
    return {
        "status": "insufficient_evidence",
        "answer": "",
        "evidence": evidence or [],
        "verification": {
            "verification_status": "insufficient_evidence",
            "unsupported_claims": [reason],
        },
        "diagnostics": diagnostics or {"case_uid": case_uid, "reason": reason},
    }


def failure_cause(internal: dict[str, Any]) -> str:
    """Why a run produced no analysis — the Research loader's retry decision rests on it.

    model_unavailable  the model could not be reached (wait it out, retry)
    llm_disabled       generation is switched off on this backend
    no_evidence        retrieval found nothing for this preset in this judgment
    rejected           the model answered and the guard refused it
    """
    diagnostics = internal.get("diagnostics") or {}
    error = diagnostics.get("llm_error")
    if error == "llm_disabled":
        return "llm_disabled"
    if error:
        return "model_unavailable"
    if not internal.get("evidence"):
        return "no_evidence"
    return "rejected"


def _present(query: str, preset: Preset | None, internal: dict[str, Any], **extra: Any) -> dict[str, Any]:
    """The response the client sees. The only place masking happens."""
    return {
        "query": mask_case_uid_in_text(query),
        "preset": preset.id if preset else None,
        "status": internal["status"],
        "answer": mask_case_uid_in_text(internal.get("answer") or ""),
        "evidence": remove_case_uid_recursive(internal.get("evidence") or []),
        "verification": remove_case_uid_recursive(internal.get("verification")),
        "candidates": [],
        "diagnostics": internal.get("diagnostics"),
        **extra,
    }


def _from_archive(
    query: str,
    preset: Preset,
    row: dict[str, Any],
    source: dict[str, Any],
    *,
    how: str,
) -> dict[str, Any]:
    """A stored analysis, shaped exactly like a live one plus its provenance."""
    prov = archive.provenance(row, source, archive.corrections_since(row["case_uid"]))
    internal = {
        "status": "ok",
        "answer": row.get("answer") or "",
        "evidence": row.get("evidence") or [],
        "verification": row.get("verification"),
        "diagnostics": {"archive": how},
    }
    return _present(query, preset, internal, archive={**prov, "hit": how != "generated"})


# ---------------------------------------------------------------------------
# The entry point
# ---------------------------------------------------------------------------

def is_preset_request(query: str, preset: Preset | None) -> bool:
    """Is this the preset's own analysis, as a Research tab asks for it?

    The query a tab sends is the preset's label. Anything else is a question
    asked through the preset's lens, which is answered but never archived.
    """
    if not preset:
        return False
    norm = re.sub(r"[^a-z0-9]+", " ", (query or "").lower()).strip()
    return norm in {
        "",
        re.sub(r"[^a-z0-9]+", " ", preset.label.lower()).strip(),
        preset.id.replace("-", " "),
    }


def run_research(
    query: str,
    *,
    case_uid: str | None = None,
    preset_id: str | None = None,
    limit: int = 10,
    refresh: bool = False,
    priority: int = P0,
    user_id: int | None = None,
    use_archive: bool = True,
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

    if not (use_archive and is_preset_request(query, preset)):
        return _present(query, preset, _research_fresh(query, case_uid, preset, limit, priority))

    source = source_version.current_source_version(case_uid)
    if source is None:
        return _present(
            query, preset, _insufficient_internal("The selected case could not be resolved.", case_uid)
        )

    try:
        return _archived_research(
            query, case_uid, preset, source, limit=limit, refresh=refresh, priority=priority, user_id=user_id
        )
    finally:
        # After the answer exists -- a stored one or a new one. Queuing costs no
        # model time: the job waits for the scheduler to find the model idle.
        enqueue_healing(case_uid, source)


def _archived_research(
    query: str,
    case_uid: str,
    preset: Preset,
    source: dict[str, Any],
    *,
    limit: int,
    refresh: bool,
    priority: int,
    user_id: int | None,
) -> dict[str, Any]:
    # 1. Remember once, reuse many times.
    if not refresh:
        stored = archive.get_current(case_uid, preset.id)
        if stored:
            return _from_archive(query, preset, stored, source, how="hit")

    # 2. Claim the generation. If someone already holds it, wait for theirs.
    claimed = archive.claim(
        case_uid=case_uid, case_id=source.get("case_id"), preset=preset,
        source=source, priority=priority, user_id=user_id,
    )
    if claimed is None:
        theirs = archive.wait_for_claim(case_uid, preset.id)
        if theirs:
            return _from_archive(query, preset, theirs, source, how="waited")
        claimed = archive.claim(
            case_uid=case_uid, case_id=source.get("case_id"), preset=preset,
            source=source, priority=priority, user_id=user_id,
        )
        if claimed is None:
            return _present(query, preset, _insufficient_internal(
                "This analysis is already being generated. Try again in a moment.", case_uid
            ), cause="busy")

    # 3. Generate. A failure never touches the previous current analysis.
    try:
        internal = _research_fresh(query, case_uid, preset, limit, priority)
    except BaseException as exc:
        if isinstance(exc, Exception) and not _is_control(exc):
            archive.fail(claimed, f"{type(exc).__name__}: {exc}")
        else:
            # Yielded, cancelled or shut down: nothing was generated, so there is
            # nothing to keep, and the preset must be claimable when it resumes.
            archive.release(claimed)
        raise

    if internal["status"] != "ok":
        archive.release(claimed)
        cause = failure_cause(internal)
        previous = archive.get_current(case_uid, preset.id) if refresh else None
        if previous:
            # The lawyer asked for a refresh and it produced nothing usable.
            # Keep showing what they had -- clearly still the old version --
            # and say the refresh failed, rather than blanking the tab.
            response = _from_archive(query, preset, previous, source, how="refresh_failed")
            response["refresh"] = {
                "status": "failed",
                "reason": " ".join((internal.get("verification") or {}).get("unsupported_claims") or [])
                or "The refresh did not produce a supported analysis.",
                "cause": cause,
            }
            return response
        return _present(query, preset, internal, cause=cause)

    # The orchestration commit point: stale check, then compare-and-set to
    # COMMITTING — after this the job cannot be cancelled, only finished.
    from Backend.orchestration.runtime import call_on_job

    try:
        call_on_job(lambda ctx: ctx.before_commit())
    except BaseException:
        archive.release(claimed)  # stopped before writing: the previous analysis stays current
        raise
    committed = archive.commit(claimed, internal)
    return _from_archive(query, preset, committed, source, how="generated")


def enqueue_healing(case_uid: str, source: dict[str, Any] | None, *, priority: int = P2) -> None:
    """Queue this case's metadata check. Never raises into a research request."""
    if not source:
        return
    try:
        from Backend.healing.queue import enqueue_heal

        enqueue_heal(case_uid, source, priority=priority)
    except ImportError:
        return
    except Exception as exc:
        log.warning("Could not queue metadata healing for %s: %s", case_uid, exc)

