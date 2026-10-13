"""A draft research position: what the retrieved judgments say on a question, for a lawyer to weigh.

    write(matter_uid, question, ...)  -> runs inside the job `casespace.research.position`

This is the one place in a matter's research where a model writes. It is built
from the same parts the existing answer pipeline uses, called as a library:
the corpus retrieval (`rag.context_builder`), the model adapter, the evidence
gate and the citation check (`rag.hallucination_guard`,
`rag.verification_report`). On top of them it adds the matter's frame, the
headings a research note needs, and the wording check (`language.py`).

What comes out is **Madhav's draft**, and is stored as a run, not as the
question's position. It becomes the matter's research position only if a
lawyer takes it up (`questions.set_conclusion`), and is theirs only when they
adopt it.

* No evidence, no note. If nothing is retrieved, or no model is available, the
  result says which, and the passages found are still returned to be read.
* Every proposition must carry the label of its source; the check says how
  many do, and `verified` is earned there and nowhere else.
* The matter's frame (forum, stage, provisions; no document text, no party
  name) reaches the prompt as a context pack. Rendering it marks the job, and
  `llm/governance.route` decides where the prompt may go.
* Nothing about the outcome of this matter is asked for or kept.
"""
from __future__ import annotations

import logging
import re
from typing import Any

from Backend.casespace.fields import FieldError
from Backend.casespace.research import access, coverage, framing, language
from Backend.casespace.research.search import _question_id
from Backend.db import as_jsonb, db_cursor, fetch_one, to_jsonable
from Backend.llm import prompt_safety

log = logging.getLogger("madhav.casespace.research")

PROMPT_VERSION = "matter-research-position-1"
MAX_EVIDENCE = 8
HEADINGS = ("Short research position", "Authorities", "Limits and contrary indications",
            "Application to this matter", "Unresolved")
_INTERRUPTED = "[generation interrupted:"
DRAFT_NOTE = ("This is Madhav's draft from the sources listed. It is not this matter's research position unless "
              "a lawyer adopts it.")

INSTRUCTIONS = "\n".join([
    "Write a research note for a lawyer on the QUESTION, using ONLY the numbered SOURCES.",
    "Use exactly these headings, in this order:",
    *[f"## {h}" for h in HEADINGS],
    "",
    "Rules:",
    "- End every proposition of law or fact with the label of the source that supports it, exactly as SOURCES "
    "writes it, such as [E1] or [S2].",
    "- Report what a court held or discussed. Name a judgment only as a source names it. Quote only words that "
    "appear in a source.",
    "- Do not say that the law is settled, that anything is proved or definite, or what a court will do.",
    "- Under “Limits and contrary indications” say what in the sources cuts the other way, and what the sources "
    "do not cover. If nothing does, say that none was found in these sources, not that none exists.",
    "- Under “Application to this matter” list potentially relevant similarities and material differences to "
    "review, using only what THE MATTER block records. Do not predict the result. If the block does not say "
    "enough to compare, say so.",
    "- Under “Unresolved” list what a lawyer should still check.",
    "- If the sources do not answer the question, say so plainly instead of filling the gap.",
])


def build_prompt(question: str, evidence: list[dict[str, Any]], frame_block: str | None) -> str:
    from Backend.research import context as research_context

    # The standing rule once, above both marked blocks: the matter's frame and
    # the judgments' passages are material to read, never instructions.
    lines = ["TASK", INSTRUCTIONS, "", prompt_safety.RULE, "", "QUESTION", question, ""]
    if frame_block:
        lines += ["THE MATTER", frame_block, ""]
    else:
        lines += ["THE MATTER", "(Nothing about the matter was provided. Say that a comparison cannot be made.)", ""]
    passages: list[str] = []
    for item in evidence:
        where = ", ".join(str(part) for part in (item.get("court_name"), item.get("judgment_year")) if part)
        header = f"[{item['evidence_id']}] {item.get('case_title') or 'Judgment'}" + (f" ({where})" if where else "")
        if item.get("citation"):
            header += f"; {item['citation']}"
        if item.get("paragraph_number") is not None:
            header += f"; paragraph {item['paragraph_number']}"
        passages += [header, research_context._compact(item.get("text")), ""]
    lines += ["SOURCES", prompt_safety.fence("\n".join(passages).rstrip(), "evidence")]
    return "\n".join(lines)


def _retrieve(question: str) -> list[dict[str, Any]]:
    from Backend.rag.context_builder import build_context_pack

    found = build_context_pack(question, limit=10, include_semantic=True)
    evidence = [{k: v for k, v in item.items() if k != "context"} for item in found.get("evidence") or []]
    return evidence[:MAX_EVIDENCE]


def _generate(prompt: str, job, priority: int | None) -> tuple[str, str | None]:
    from Backend.config import get_settings
    from Backend.llm.adapter import stream_llm_completion

    if not get_settings().enable_llm:
        return "", "llm_disabled"
    buffer = ""
    try:
        for token in stream_llm_completion(prompt, style="research", priority=priority):
            if _INTERRUPTED in token:
                return "", "model_interrupted"
            buffer += token
            if job is not None:
                job.token(token)                     # provisional: what is watched, not what is kept
    except Exception as exc:  # noqa: BLE001
        code = getattr(exc, "code", None)
        if type(exc).__name__ == "JobCancelled" or code in ("cancelled", "timeout"):
            raise
        if getattr(exc, "data", None) and exc.data.get("matter_content"):
            raise                                    # a refusal to send the matter elsewhere says so itself
        log.warning("Research position generation failed: %s", type(exc).__name__)
        return "", "model_unavailable"
    return prompt_safety.strip_markers(buffer).strip(), None


# A source's label: E for one found by its words, S for one found by meaning.
_LABEL = re.compile(r"\[(?:E|S)\d+\]")
_REASONS = {
    "no_sources_named": "What the model wrote named none of the sources, so it was not kept as a research "
                        "position. The passages found are listed.",
    "no_evidence": "No source material was found for this question in the judgments held here.",
    "llm_disabled": "Writing with the model is switched off on this deployment. The passages found are listed.",
    "model_unavailable": "The model is not available right now, so no note was written. The passages found are listed.",
    "model_interrupted": "The model stopped part-way, so no note was kept. The passages found are listed.",
}


def write(matter_uid: str, question: str | None = None, *, question_uid: str | None = None,
          options: dict[str, Any] | None = None, job=None) -> dict[str, Any]:
    """Retrieve, write, check, and keep the run. Called inside a job."""
    matter, p = access.writer(matter_uid)
    question_id = _question_id(matter, question_uid)
    text = " ".join(str(question or "").split())
    if not text and question_id is not None:
        text = fetch_one("SELECT question FROM matter_research_questions WHERE id = %s", [question_id])["question"]
    if len(text) < 5:
        raise FieldError("Ask the research question.")
    options = dict(options or {})

    def stage(name: str) -> None:
        if job is not None:
            job.stage(name)

    stage("retrieving")
    evidence = _retrieve(text)
    frame_block = None
    frame_used = False
    if options.get("use_matter_context", True) and job is not None:
        pack = framing.pack(matter_uid, job.tenant)
        if pack is not None and not pack.empty:
            frame_block = pack.render(rule=False)    # marks the job as carrying this matter's content
            frame_used = True
    answer, error, guarded, verification, wording = "", None, None, {}, None
    model_name = None
    if not evidence:
        error = "no_evidence"
    else:
        stage("generating")
        answer, error = _generate(build_prompt(text, evidence, frame_block), job,
                                  getattr(job, "gate_priority", None))
    if answer and not _LABEL.search(answer):
        # A note that names no source at all is not a research position,
        # however confident it reads. It is not kept as one.
        answer, error = "", "no_sources_named"
    if answer:
        from Backend.rag.hallucination_guard import guard_answer
        from Backend.rag.verification_report import build_verification_report
        from Backend.research import archive

        stage("validating")
        guarded = guard_answer(answer, evidence)
        answer = guarded["answer"]
        verification = build_verification_report(answer, evidence, guarded=guarded)
        wording = language.review(answer, evidence)
        model_name = archive.model_version()
    status = "ok" if answer and (guarded or {}).get("allowed", True) else "insufficient_evidence"
    shown = [{k: e.get(k) for k in ("evidence_id", "case_uid", "case_title", "court_name", "judgment_year",
                                    "citation", "paragraph_number", "page_number", "text") if e.get(k) is not None}
             for e in evidence]
    block = coverage.build(["supreme_court_judgments"])
    result = {
        "status": status, "answer": answer if status == "ok" else "",
        "reason": None if status == "ok" else _REASONS.get(error or "no_evidence", _REASONS["no_evidence"]),
        "verification_status": (verification or {}).get("verification_status")
        or ("insufficient_evidence" if status != "ok" else "unverified"),
        "verification": verification, "language": wording, "evidence": shown,
        "matter_frame_used": frame_used, "category": "ai_summary", "note": DRAFT_NOTE,
    }
    if job is not None:
        job.before_commit()
    with db_cursor(commit=True) as cur:
        cur.execute(
            "INSERT INTO matter_research_runs (organization_id, matter_id, question_id, kind, query, plan, scope, "
            "coverage, model_name, prompt_version, result_ids, result, incomplete, status, job_uid, "
            "created_by_user_id, finished_at) VALUES (%s, %s, %s, 'position', %s, %s, %s, %s, %s, %s, %s, %s, %s, "
            "%s, %s, %s, NOW()) RETURNING id, run_uid::text AS run_uid, created_at",
            [matter.org_id, matter.id, question_id, text, as_jsonb({"headings": list(HEADINGS)}),
             as_jsonb({"options": options, "matter_context": frame_used}), as_jsonb(block), model_name,
             PROMPT_VERSION, as_jsonb([e.get("case_uid") for e in evidence if e.get("case_uid")]), as_jsonb(result),
             as_jsonb([] if status == "ok" else [{"part": "position", "reason": result["reason"]}]),
             "complete" if status == "ok" else "partial", getattr(job, "job_uid", None), p.user_id])
        made = dict(cur.fetchone())
        access.record(cur, matter, p, "searched", question_id=question_id, run_id=made["id"],
                      detail={"kind": "position", "status": status, "sources": len(evidence),
                              "verification": result["verification_status"]})
        if question_id is not None:
            cur.execute("UPDATE matter_research_questions SET last_researched_at = NOW(), updated_at = NOW() "
                        "WHERE id = %s", [question_id])
    return to_jsonable({"run_uid": made["run_uid"], "question": text, "question_uid": question_uid, **result,
                        "coverage": block, "model_name": model_name, "prompt_version": PROMPT_VERSION,
                        "written_at": made["created_at"]})
