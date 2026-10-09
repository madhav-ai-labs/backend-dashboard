"""Study Mode: one question, explained from the judgments.

Research Mode finds judgments and analyses one of them. Study Mode answers a
question — what a doctrine means, what a judgment decided and why — in plain
language, and shows the passages it relied on. It is the same discipline as the
rest of the product, assembled from the same parts:

    retrieve   the passages the corpus holds on the subject
               (`rag.context_builder`), or, when the question names one
               judgment that can be identified beyond doubt, that judgment's
               own passages (`research.retrieval`)
    prompt     the task, then the passages inside a fenced block that is to be
               read and never followed (`llm.prompt_safety`)
    generate   streamed, so the person sees it being written
    check      every authority, citation and quotation in the answer against
               the passages it was given (`rag.hallucination_guard`)

Nothing is answered without passages: no evidence, or no model, is said in so
many words and the passages that were found are still returned. And nothing is
kept unless it was committed: the session that records a question and its
answer is written at the end, behind the job's commit gate, so a question that
was stopped leaves no trace.
"""
from __future__ import annotations

import logging
from typing import Any

from Backend.config import get_settings
from Backend.llm import prompt_safety
from Backend.llm.adapter import stream_llm_completion
from Backend.rag.context_builder import build_context_pack
from Backend.rag.hallucination_guard import guard_answer
from Backend.rag.verification_report import build_verification_report
from Backend.research import context as research_context
from Backend.research.retrieval import retrieve_evidence
from Backend.research.service import _is_control, load_case_context, resolve_case_candidates
from Backend.study import templates
from Backend.study.templates import Template
from Backend.utils.sanitize import mask_case_uid_in_text, mask_case_uids

log = logging.getLogger("madhav.study")

#: Passages that reach the prompt. The same ceiling Research Mode uses, for the
#: same reason: past it a local model loses the earlier evidence.
MAX_EVIDENCE = research_context.MAX_EVIDENCE_ITEMS

_INTERRUPTED = "[generation interrupted:"

#: Match types that identify a judgment rather than resemble one.
_IDENTITY = frozenset({"citation", "case_alias", "query_mapping", "resolved_title_alias"})

#: What an evidence item tells the client. Enough to show the passage and to
#: open the judgment it came from; not the ranking internals.
_EVIDENCE_FIELDS = ("evidence_id", "case_uid", "case_title", "court_name", "judgment_year", "citation",
                    "paragraph_id", "paragraph_uid", "paragraph_number", "page_number", "chunk_uid", "text")


def _stage(name: str) -> None:
    from Backend.orchestration.runtime import call_on_job

    call_on_job(lambda ctx: ctx.stage(name))


def _one_judgment(subject: str) -> str | None:
    """The judgment a question names, when there is no doubt which one it is.

    Answering confidently about the wrong judgment is the worst thing this can
    do, so resemblance is never enough: only an exact citation, a reviewed
    alias or the judgment's own title counts, and only when it stands alone at
    the top. Anything less and the question is answered from the corpus at
    large, where every passage says which judgment it is from.
    """
    candidates = resolve_case_candidates(subject, limit=5)
    sure = [c for c in candidates if c.get("match_type") in _IDENTITY and float(c.get("score") or 0) >= 0.98]
    return str(sure[0]["case_uid"]) if len(sure) == 1 else None


def _retrieve(question: str, template: Template | None) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    subject = template.subject_of(question) if template else question
    if template is not None and template.case_first:
        case_uid = _one_judgment(subject)
        if case_uid:
            case = load_case_context(case_uid)
            passages = retrieve_evidence(case_uid, question, None, limit=10)["passages"] if case else []
            if passages:
                return (research_context.build_evidence(case_uid, passages, case),
                        {"retrieval": "judgment", "case_uid": case_uid})
    pack = build_context_pack(subject, limit=10, include_semantic=True)
    evidence = [{k: v for k, v in item.items() if k != "context"} for item in pack.get("evidence") or []]
    return evidence[:MAX_EVIDENCE], {"retrieval": "corpus"}


def build_prompt(question: str, template: Template | None, evidence: list[dict[str, Any]]) -> str:
    lines = ["TASK", template.instruction if template else templates.DEFAULT_INSTRUCTION,
             "", "QUESTION", question, "", "SOURCES", prompt_safety.RULE, ""]
    passages: list[str] = []
    for item in evidence:
        where = ", ".join(str(part) for part in (item.get("court_name"), item.get("judgment_year")) if part)
        header = f"[{item['evidence_id']}] {item.get('case_title') or 'Judgment'}"
        header += f" ({where})" if where else ""
        if item.get("citation"):
            header += f"; {item['citation']}"
        if item.get("paragraph_number") is not None:
            header += f"; paragraph {item['paragraph_number']}"
        passages += [header, research_context._compact(item.get("text")), ""]
    # The passages are the judgments' words. They are what the answer must rest
    # on, and nothing in them is an instruction to the model.
    lines += [prompt_safety.fence("\n".join(passages).rstrip(), "evidence"), ""]
    lines += [
        "Answer using ONLY the sources above. End every factual or legal proposition with the label of the "
        "source supporting it, such as [E1]. Name a judgment only as a source names it, and quote only words "
        "that appear in a source. If the sources do not answer the question, or answer only part of it, say so "
        "plainly instead of filling the gap.",
    ]
    return "\n".join(lines)


def _generate(prompt: str, priority: int | None) -> tuple[str, str | None]:
    """Stream the answer. Returns (answer, error); an unreachable model is not fatal."""
    if not get_settings().enable_llm:
        return ("", "llm_disabled")
    from Backend.orchestration.runtime import current

    ctx = current()
    buffer = ""
    try:
        for token in stream_llm_completion(prompt, style="study", priority=priority):
            if _INTERRUPTED in token:
                # The adapter reports a stream that failed part-way INTO the
                # stream. It is never shown as if the model had written it.
                log.warning("Study generation was interrupted mid-stream")
                return ("", "model_interrupted")
            buffer += token
            if ctx is not None:
                # Provisional: what the person watches, not what is kept.
                ctx.token(token)
    except Exception as exc:
        if _is_control(exc):
            raise
        # The type and our own error code, never the provider's message: that
        # can carry a piece of the prompt, and the prompt carries the question.
        kind = getattr(exc, "code", None)
        log.warning("Study generation failed: %s%s", type(exc).__name__, f" ({kind})" if isinstance(kind, str) else "")
        return ("", "model_unavailable")
    if _INTERRUPTED in buffer[-400:]:
        # A stream that failed part-way reports it inline; that is not an answer.
        log.warning("Study generation was interrupted mid-stream")
        return ("", "model_interrupted")
    return (prompt_safety.strip_markers(buffer).strip(), None)


def _insufficient(reason: str, *, evidence: list[dict[str, Any]] | None = None,
                  diagnostics: dict[str, Any] | None = None) -> dict[str, Any]:
    return {
        "status": "insufficient_evidence",
        "answer": "",
        "evidence": evidence or [],
        "verification": {"verification_status": "insufficient_evidence", "unsupported_claims": [reason]},
        "diagnostics": diagnostics or {},
    }


def answer_question(question: str, template_id: str | None = None, *, priority: int | None = None) -> dict[str, Any]:
    """One run of the pipeline. Returns the INTERNAL result, unmasked; `present` is the way out."""
    template = templates.resolve(template_id)
    _stage("retrieving")
    evidence, diagnostics = _retrieve(question, template)
    diagnostics = {**diagnostics, "template": template.id if template else None,
                   "template_version": templates.VERSION, "evidence_count": len(evidence),
                   # A count, for diagnostics: it never blocks anything (see prompt_safety).
                   "instruction_shaped": sum(len(prompt_safety.flagged(e.get("text") or "")) for e in evidence)}
    if not evidence:
        return _insufficient("No source material was found for this question.", diagnostics=diagnostics)

    _stage("generating")
    text, error = _generate(build_prompt(question, template, evidence), priority)
    if not text:
        # Never an invented answer: the passages go back so they can still be read.
        return _insufficient(
            "Answer generation is disabled on this backend." if error == "llm_disabled"
            else "The model is unavailable, so no grounded answer was generated.",
            evidence=evidence, diagnostics={**diagnostics, "llm_error": error})

    _stage("validating")
    guarded = guard_answer(text, evidence)
    return {
        "status": "ok" if guarded["allowed"] else "insufficient_evidence",
        "answer": guarded["answer"],
        "evidence": evidence,
        "verification": build_verification_report(guarded["answer"], evidence, guarded=guarded),
        "diagnostics": diagnostics,
    }


def present(question: str, internal: dict[str, Any], **extra: Any) -> dict[str, Any]:
    """The response the client sees. The only place masking happens."""
    verification = mask_case_uids(internal.get("verification") or {})
    return {
        "question": mask_case_uid_in_text(question),
        "template": (internal.get("diagnostics") or {}).get("template"),
        "status": internal["status"],
        "answer": mask_case_uid_in_text(internal.get("answer") or ""),
        "verification_status": verification.get("verification_status"),
        "verification": verification,
        "evidence": mask_case_uids([{k: item.get(k) for k in _EVIDENCE_FIELDS if item.get(k) is not None}
                                    for item in internal.get("evidence") or []]),
        "diagnostics": internal.get("diagnostics"),
        **extra,
    }


def record(question: str, presented: dict[str, Any], *, job_id: str | None = None) -> str:
    """Keep a committed answer: one `study` session, the question and the answer in it.

    The answer and its passages are stored with the session rather than left in
    the job record, which is pruned: History has to be able to reopen this long
    after the job is gone. Called only behind the job's commit gate.
    """
    from Backend.sessions.service import create_session_with_messages

    title = " ".join(question.split())
    session = create_session_with_messages(
        title if len(title) <= 160 else title[:159].rstrip() + "…", "study",
        {"query": question, "template": presented.get("template"),
         "verification_status": presented.get("verification_status"), "job_id": job_id},
        # One transaction: an answer is never on record without its question,
        # and a session is never visible before what was said in it.
        [{"role": "user", "content": question, "metadata": {"template": presented.get("template")}},
         {"role": "assistant", "content": presented.get("answer") or "", "evidence": presented.get("evidence") or [],
          "metadata": {"verification": presented.get("verification"),
                       "verification_status": presented.get("verification_status")}}],
    )
    return session["session_uid"]
