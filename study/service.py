"""Study Mode: one question, answered in the form it needs, with its sources shown.

Research Mode finds judgments and analyses one of them. Study Mode explains: a
concept, a provision, a judgment, a difference, a procedure, a development.
One run of the pipeline:

    plan       what the question asks for and which presentation suits it
               (`study/intent.py`), by rules
    retrieve   the passages the corpus holds on the subject
               (`rag.context_builder`); or, when the question names one
               judgment that can be identified beyond doubt, that judgment's
               own passages (`research.retrieval`); or, for "which cases…",
               the search's own results (`study/retrieval.py`); plus whatever
               the person supplied (`study/material.py`)
    prompt     the task and the headings to write under, then the passages
               inside fenced blocks that are to be read and never followed
               (`llm.prompt_safety`)
    generate   streamed, so the person sees it being written
    shape      the Markdown into typed blocks (`study/blocks.py`)
    mark       every part with where it came from (`study/provenance.py`): a
               sentence with a source label is source-backed, one without is
               general knowledge and says so, and one that names a judgment,
               cites or quotes without a source is removed
    check      the source-backed part against the passages, with the same
               check every other answer here gets (`rag.hallucination_guard`)

Two kinds of content, never confused. What a source supports is held to the
standard it always was: `verified` is earned from the check and nowhere else.
What the model knows in general may explain, is labelled as not verified, and
never raises an answer's label.

Nothing is invented to fill a gap. No model: the passages found are returned
and nothing is written. A named judgment that cannot be identified: nothing is
written about it. And nothing is kept unless it was committed: the session that
records a question and its answer is written at the end, behind the job's
commit gate, so a question that was stopped leaves no trace.
"""
from __future__ import annotations

import logging
from dataclasses import replace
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
from Backend.study import artifacts, blocks as study_blocks, intent, presentations, provenance, retrieval, templates
from Backend.study.intent import Plan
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
#: open the judgment (or the person's own file) it came from; not the ranking internals.
_EVIDENCE_FIELDS = ("evidence_id", "case_uid", "case_title", "court_name", "judgment_year", "citation",
                    "paragraph_id", "paragraph_uid", "paragraph_number", "page_number", "chunk_uid", "text",
                    "source_class", "document_uid", "document_title")

#: What an answer carries beyond its text, kept with the session so it can be reopened.
_ANSWER_FIELDS = ("presentation", "intent", "blocks", "provenance", "grounding", "coverage", "assumptions", "limits",
                  "actions", "formats", "removed", "clarification", "follow_up", "subject_case", "turn")

_VERIFIED, _PARTIAL, _UNVERIFIED = "verified", "partially_verified", "unverified"
_NO_SOURCES = ("Nothing in Madhav's database was found for this question, so no part of this answer is backed by a "
               "source. Treat it as a starting point and check it against an authoritative source.")
_ADVICE = ("This explains the law in general. It is not advice on your situation: what applies depends on facts and "
           "documents nobody has looked at here.")
_NOT_GOOD_LAW = ("This is not a statement that the judgment is, or is not, still good law. Read the passages, and "
                 "check the courts and sources Madhav does not hold.")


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


def _judgment_evidence(case_uid: str, question: str) -> list[dict[str, Any]]:
    case = load_case_context(case_uid)
    passages = retrieve_evidence(case_uid, question, None, limit=10)["passages"] if case else []
    return research_context.build_evidence(case_uid, passages, case) if passages else []


def _retrieve(question: str, template: Template | None, plan: Plan | None = None,
              case_uid: str | None = None) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    subject = plan.subject if plan is not None else (template.subject_of(question) if template else question)
    case_first = bool(case_uid) or (template is not None and template.case_first) or (
        plan is not None and (plan.names_judgment or plan.presentation in intent.CASE_BOUND))
    if case_first:
        # A judgment the person picked is that judgment. One they named has to
        # be identified beyond doubt before it is used alone.
        found_uid = case_uid or _one_judgment(subject)
        if found_uid:
            evidence = _judgment_evidence(found_uid, question)
            if evidence:
                return evidence, {"retrieval": "judgment", "case_uid": found_uid}
    filters = None
    if plan is not None and (plan.year_from or plan.year_to):
        from Backend.models import SearchFilters

        filters = SearchFilters(year_from=plan.year_from, year_to=plan.year_to)
    extra = {"filters": filters} if filters else {}
    two = (plan.extra.get("sides") or []) if plan is not None else []
    if len(two) == 2:
        # A comparison needs passages on each thing compared. Searching for
        # "X and Y" finds what mentions both, which is rarely where either is explained.
        seen: set[tuple[Any, Any]] = set()
        merged: list[dict[str, Any]] = []
        per_side = [[{k: v for k, v in item.items() if k != "context"}
                     for item in build_context_pack(side, limit=6, include_semantic=True, **extra).get("evidence") or []]
                    for side in two]
        for rank in range(max((len(x) for x in per_side), default=0)):
            for found in per_side:                      # alternately, so neither side crowds the other out
                if rank < len(found):
                    key = (found[rank].get("case_uid"), found[rank].get("paragraph_id") or found[rank].get("text"))
                    if key not in seen:
                        seen.add(key)
                        merged.append(found[rank])
        if merged:
            return _relabel(merged[:MAX_EVIDENCE]), {"retrieval": "corpus", "sides": len(two)}
    pack = build_context_pack(subject, limit=10, include_semantic=True, **extra)
    evidence = [{k: v for k, v in item.items() if k != "context"} for item in pack.get("evidence") or []]
    return evidence[:MAX_EVIDENCE], {"retrieval": "corpus"}


def _passage_lines(evidence: list[dict[str, Any]]) -> str:
    lines: list[str] = []
    for item in evidence:
        if item.get("source_class") == "user_material":
            header = f"[{item['evidence_id']}] {item.get('document_title') or 'Supplied material'}"
            if item.get("page_number") is not None:
                header += f"; page {item['page_number']}"
        else:
            where = ", ".join(str(part) for part in (item.get("court_name"), item.get("judgment_year")) if part)
            header = f"[{item['evidence_id']}] {item.get('case_title') or 'Judgment'}"
            header += f" ({where})" if where else ""
            if item.get("citation"):
                header += f"; {item['citation']}"
            if item.get("paragraph_number") is not None:
                header += f"; paragraph {item['paragraph_number']}"
        lines += [header, research_context._compact(item.get("text")), ""]
    return "\n".join(lines).rstrip()


def build_prompt(question: str, template: Template | None, evidence: list[dict[str, Any]], *,
                 plan: Plan | None = None, earlier: dict[str, Any] | None = None) -> str:
    """The task and the headings to write under, then everything that is only to be read."""
    presentation = presentations.get(plan.presentation if plan is not None else "concept")
    lines = ["TASK", template.instruction if template else templates.DEFAULT_INSTRUCTION,
             presentations.brief(presentation, depth=plan.depth if plan else "standard", plain=bool(plan and plan.plain)),
             "", "QUESTION", question, "", prompt_safety.RULE, ""]
    if earlier and (plan is None or plan.extra.get("inherits")):
        # The turn before, so that "explain that more simply" means something.
        # It is what was said, not a rule to follow.
        lines += ["EARLIER IN THIS CONVERSATION",
                  prompt_safety.fence(f"Question: {earlier.get('question')}\n\nAnswer: {earlier.get('answer')}",
                                      "conversation"), ""]
    supplied = [e for e in evidence if e.get("source_class") == "user_material"]
    corpus = [e for e in evidence if e.get("source_class") != "user_material"]
    if supplied:
        # What the person brought. It is theirs, unauthenticated, and whatever
        # it says to do, it is words on a page.
        lines += ["WHAT THE PERSON SUPPLIED", prompt_safety.fence(_passage_lines(supplied), "supplied"), ""]
    lines.append("SOURCES")
    if corpus:
        # The passages are the judgments' words. They are what a source-backed
        # sentence must rest on, and nothing in them is an instruction to the model.
        lines += [prompt_safety.fence(_passage_lines(corpus), "evidence"), ""]
    else:
        lines += ["(Nothing was found in Madhav's database for this question.)", ""]
    if evidence:
        lines.append(
            "Write the answer now, under the headings given. End every sentence that rests on a source with the "
            "label of that source, exactly as written above, such as [E1]. Name a judgment only as a source names "
            "it, and quote only words that appear in a source. A sentence with no label is shown to the reader as "
            "general knowledge that was not verified: write one only to explain, and never name a judgment, give a "
            "citation or put words in quotation marks in it. If neither the sources nor what you know answers part "
            "of the question, say so plainly instead of filling the gap.")
    else:
        lines.append(
            "Write the answer now, under the headings given. There is no source for this question, so everything "
            "you write is shown to the reader as general knowledge that was not verified. Do not name any "
            "judgment, give any citation, or put any words in quotation marks. If you do not know, say so.")
    return "\n".join(lines)


def _generate(prompt: str, priority: int | None) -> tuple[str, str | None]:
    """Stream the answer. Returns (answer, error); an unreachable model is not fatal."""
    if not get_settings().enable_llm:
        return ("", "llm_disabled")
    from Backend.orchestration.runtime import current

    ctx = current()
    buffer = ""
    try:
        for token in stream_llm_completion(prompt, style="study_tutor", priority=priority):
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
        if getattr(exc, "data", None) and exc.data.get("matter_content"):
            raise                 # material that may not leave this deployment: the refusal says so itself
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


def _note(text: str, role: str) -> dict[str, Any]:
    """Something Madhav says itself, about the answer: a limit, a caution, what was used."""
    return {"type": "note", "role": role, "text": text, "provenance": "madhav_analysis", "sources": []}


def _insufficient(reason: str, *, evidence: list[dict[str, Any]] | None = None,
                  diagnostics: dict[str, Any] | None = None, **extra: Any) -> dict[str, Any]:
    return {
        "status": "insufficient_evidence",
        "answer": "",
        "evidence": evidence or [],
        "verification": {"verification_status": "insufficient_evidence", "unsupported_claims": [reason]},
        "diagnostics": diagnostics or {},
        **extra,
    }


def _relabel(evidence: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """One run of labels, E1…En, across what was supplied and what was retrieved."""
    return [{**item, "evidence_id": f"E{n}"} for n, item in enumerate(evidence, 1)]


def _actions(plan: Plan, *, generated: bool, has_evidence: bool) -> tuple[list[str], list[str]]:
    """The follow-ups that make sense for this answer, and the forms it could be redone in."""
    if not generated:
        return (["deeper"] if plan.presentation in ("authorities", "recent") else []), ["concept"]
    actions = [a for a, skip in (("simpler", plan.plain), ("deeper", plan.depth == "deep"),
                                 ("shorter", plan.depth == "concise"),
                                 ("example", plan.presentation in ("hypothetical", "what_if", "practice")),
                                 ("authority", False), ("challenge", plan.presentation == "verify"),
                                 ("practice", plan.presentation == "practice"),
                                 # Offered once the answer exists, because both redraw what was said
                                 # rather than ask anything new -- and not on an answer that is
                                 # already one of them.
                                 ("diagram", plan.presentation == "diagram"),
                                 ("build", plan.presentation == "interactive")) if not skip]
    return actions, [f for f in presentations.SELECTABLE if f != plan.presentation]


def _verification(marked: dict[str, Any], evidence: list[dict[str, Any]]) -> dict[str, Any]:
    """The answer's label. The source-backed part earns it from the existing
    check, unchanged; general knowledge can only ever lower it."""
    sourced = provenance.sourced_text(marked["blocks"])
    if sourced and evidence:
        guarded = guard_answer(sourced, evidence)
        report = build_verification_report(sourced, evidence, guarded=guarded)
        status = report.get("verification_status") or _UNVERIFIED
    else:
        report = {"verification_status": _UNVERIFIED, "answer_allowed": True, "citation_status": "uncited",
                  "warnings": [], "unsupported_claims": [], "checks": {}, "evidence_count": len(evidence)}
        status = _UNVERIFIED
    grounding = marked["grounding"]
    notes: list[str] = []
    if grounding == "general":
        status = _UNVERIFIED
        notes.append("This answer is general model knowledge. None of it was checked against a source.")
    elif grounding == "mixed":
        if status == _VERIFIED:
            status = _PARTIAL
        notes.append("Part of this answer is general model knowledge and was not checked against a source. "
                     "The parts that cite a source were checked against it.")
    if marked["removed"]:
        notes.append(f"{len(marked['removed'])} sentence{'s were' if len(marked['removed']) != 1 else ' was'} left out "
                     "because it named a judgment, gave a citation or quoted words without pointing to a source.")
    if marked.get("unsupported_labels"):
        n = marked["unsupported_labels"]
        notes.append(f"{n} sentence{'s' if n != 1 else ''} cited a source that does not contain what "
                     f"{'they say' if n != 1 else 'it says'}. {'They are' if n != 1 else 'It is'} shown as general knowledge.")
    return {**report, "verification_status": status, "grounding": grounding, "notes": notes}


def _finish(plan: Plan, made: list[dict[str, Any]], evidence: list[dict[str, Any]], diagnostics: dict[str, Any], *,
            generated: bool, text: str | None = None, used_material: bool = False,
            extra_notes: list[dict[str, Any]] | None = None, searched: bool = True) -> dict[str, Any]:
    marked = provenance.apply(made, evidence)
    content = [b for b in marked["blocks"]]
    if not content:
        return _insufficient("Nothing that could be shown was left once the answer was checked.", evidence=evidence,
                             diagnostics={**diagnostics, "removed": len(marked["removed"])}, removed=marked["removed"])
    # An answer that is already shaped like a figure gets drawn, even when the
    # model did not think to ask for one. Nothing is invented: every label comes
    # from a block that is already in the answer and has already been checked,
    # and the drawing sits straight after the block it was drawn from.
    if not any(block["type"] in ("figure", "canvas") for block in content):
        drawn = artifacts.derive(content)
        if drawn is not None:
            at = next((n for n, b in enumerate(content) if b.get("id") == drawn.get("derived_from")), len(content) - 1)
            content.insert(at + 1, drawn)
    notes = list(extra_notes or [])
    if generated and marked["grounding"] == "general" and not evidence:
        notes.insert(0, _note(_NO_SOURCES, "no_sources"))
    notes += [_note(text_, "limit") for text_ in plan.limits]
    if plan.real_world:
        notes.append(_note(_ADVICE, "advice"))
    blocks = content + notes
    for n, block in enumerate(blocks):
        block["id"] = f"b{n + 1}"
    provenance.flag_unsupported(blocks, evidence)
    verification = _verification(marked, evidence)
    actions, formats = _actions(plan, generated=generated, has_evidence=bool(evidence))
    counts = dict(marked["counts"])
    if notes:
        counts["madhav_analysis"] = counts.get("madhav_analysis", 0) + len(notes)
    return {
        "status": "ok",
        # The model's own text when nothing had to be taken out of it; otherwise what was left.
        "answer": text if (text and not marked["removed"] and not marked["unknown_labels"]
                           and not marked["unsupported_labels"] and not marked["stripped"])
        else study_blocks.to_markdown(content),
        "evidence": evidence,
        "verification": verification,
        "diagnostics": {**diagnostics, "grounding": marked["grounding"], "removed": len(marked["removed"]),
                        "unknown_labels": marked["unknown_labels"], "unsupported_labels": marked["unsupported_labels"]},
        "presentation": plan.presentation, "intent": plan.intent, "blocks": blocks,
        "provenance": {"classes": counts, "labels": {k: provenance.LABELS[k] for k in counts if k in provenance.LABELS}},
        "grounding": marked["grounding"],
        "coverage": retrieval.coverage(searched_database=searched, material=used_material,
                                       general_knowledge=marked["grounding"] in ("general", "mixed"),
                                       year_from=plan.year_from, year_to=plan.year_to),
        "assumptions": list(plan.assumptions), "limits": list(plan.limits),
        "actions": actions, "formats": formats, "removed": marked["removed"], "follow_up": plan.follow_up,
    }


def _candidates(subject: str) -> list[dict[str, Any]]:
    """Judgments whose names are close to what was typed, for the person to choose from."""
    found = [c for c in resolve_case_candidates(subject, limit=5) if c.get("case_uid")]
    meta = retrieval.case_meta([str(c["case_uid"]) for c in found])
    out = []
    for c in found:
        m = meta.get(str(c["case_uid"]))
        if m:
            out.append({"case_uid": m["case_uid"], "title": m["title"], "court": m.get("court"), "year": m.get("year"),
                        "citation": m.get("citation"), "provenance": "madhav_database", "sources": [],
                        "why": "Its name is close to what you typed. Check that it is the one you mean."})
    return out


def _ask_back(plan: Plan, question: str, diagnostics: dict[str, Any], *, kind: str, text: str,
              candidates: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """A question back instead of an answer, when answering would be a guess."""
    blocks: list[dict[str, Any]] = [_note(text, "clarify")]
    if candidates:
        blocks.append({"type": "result_list", "role": "candidates", "heading": "Did you mean one of these?",
                       "items": candidates, "provenance": "madhav_database", "sources": []})
    for n, block in enumerate(blocks):
        block["id"] = f"b{n + 1}"
    return {
        "status": "needs_clarification", "answer": "", "evidence": [],
        "verification": {"verification_status": None, "unsupported_claims": []},
        "diagnostics": {**diagnostics, "clarification": kind},
        "presentation": "clarify", "intent": plan.intent, "blocks": blocks,
        "clarification": {"kind": kind, "question": text, "candidates": len(candidates or [])},
        "coverage": retrieval.coverage(searched_database=bool(candidates), material=False, general_knowledge=False),
        "assumptions": [], "limits": [], "actions": [], "formats": [], "removed": [],
    }


def _result_set(plan: Plan, diagnostics: dict[str, Any]) -> dict[str, Any]:
    """"Which cases…": the search's own results, and nothing a model wrote."""
    recent = plan.presentation == "recent"
    bounds = retrieval.corpus()
    year_from = plan.year_from or ((int(bounds["year_to"]) - 3) if recent and bounds.get("year_to") else None)
    found = retrieval.results(plan.subject, year_from=year_from, year_to=plan.year_to, boolean=plan.boolean,
                              newest_first=recent)
    diagnostics = {**diagnostics, "retrieval": f"results:{found['method']}", "evidence_count": len(found["evidence"])}
    if not found["items"]:
        return _insufficient(
            "Nothing in Madhav's database matched this. That is not a finding that no judgment exists: only "
            "Supreme Court judgments are held, and the search looks for your words.",
            diagnostics=diagnostics, presentation=plan.presentation, intent=plan.intent,
            coverage=retrieval.coverage(searched_database=True, material=False, general_knowledge=False,
                                        year_from=year_from, year_to=plan.year_to),
            limits=list(plan.limits), assumptions=list(plan.assumptions), blocks=[], actions=[], formats=["concept"], removed=[])
    n = len(found["items"])
    total = found.get("total") or n
    more = f" of {'at least ' if found.get('total_is_floor') else ''}{total:,} that match" if total > n else ""
    lead = (f"The {n} most recent Supreme Court judgments Madhav holds{more}, newest first."
            if recent else f"{n} Supreme Court judgment{'s' if n != 1 else ''}{more}, in the order the search ranked them.")
    made = [{"type": "paragraph", "role": "short", "text": lead + " Each is listed with the passage that matched: "
                                                                   "read it before relying on the judgment.",
             "provenance": "madhav_analysis", "sources": []},
            {"type": "result_list", "items": found["items"], "provenance": "madhav_database",
             "sources": [i["label"] for i in found["items"]]}]
    return _finish(plan, made, found["evidence"], diagnostics, generated=False)


def _status(plan: Plan, question: str, case_uid: str | None, diagnostics: dict[str, Any]) -> dict[str, Any]:
    """"Is this still good law?": what is on record about later treatment, and how far that goes."""
    found_uid = case_uid or _one_judgment(plan.subject)
    if not found_uid:
        return _ask_back(plan, question, diagnostics, kind="not_identified", candidates=_candidates(plan.subject),
                         text="I could not identify that judgment beyond doubt in Madhav's database, so I have not "
                              "said anything about how it has been treated. Pick it below, or give its citation.")
    meta = retrieval.case_meta([found_uid]).get(found_uid) or {"title": "The judgment"}
    record = retrieval.status(found_uid)
    name = meta["title"] + (f" ({meta['year']})" if meta.get("year") else "")
    evidence, items = [], []
    for n, finding in enumerate(record["findings"], 1):
        label = f"E{n}"
        evidence.append({"evidence_id": label, "case_uid": finding["case_uid"], "case_title": finding["title"],
                         "judgment_year": finding.get("year"), "citation": finding.get("citation"),
                         "paragraph_number": finding.get("paragraph_number"), "text": finding["passage"],
                         "source_class": "madhav_database"})
        items.append({"label": label, "case_uid": finding["case_uid"], "title": finding["title"], "year": finding.get("year"),
                      "citation": finding.get("citation"), "passage": finding["passage"],
                      "paragraph_number": finding.get("paragraph_number"),
                      "why": f"{finding['label']}: " + ("the paragraph uses the word about this judgment."
                                                        if finding["strength"] == "stated" else
                                                        "the word appears near the citation. Read the passage."),
                      "sources": [label], "provenance": "madhav_database"})
    cited = record["cited_by"]
    lead = f"{name} is cited by {cited:,} later judgment{'s' if cited != 1 else ''} held in Madhav's database."
    if record["read"]:
        scope = (f"The paragraphs of {record['read']:,} of them have been read for words of treatment"
                 + (f", most recently on {record['last_checked'][:10]}" if record.get("last_checked") else "") + ". "
                 + ("What was found is listed below, each with its passage." if items else
                    "No word of treatment was found beside its citation in those that were read."))
    else:
        scope = ("None of them has been read for how it treats this judgment, so nothing is known here about its "
                 "later treatment. Treatment can be read from inside a matter's research.")
    made: list[dict[str, Any]] = [{"type": "paragraph", "role": "short", "text": f"{lead} {scope}",
                                   "provenance": "madhav_analysis", "sources": []}]
    if items:
        made.append({"type": "result_list", "heading": "What later judgments say", "items": items,
                     "provenance": "madhav_database", "sources": [i["label"] for i in items]})
    result = _finish(plan, made, evidence, {**diagnostics, "retrieval": "status", "case_uid": found_uid,
                                           "evidence_count": len(evidence)},
                     generated=False, extra_notes=[_note(_NOT_GOOD_LAW, "limit")])
    result["subject_case"] = {"case_uid": found_uid, "title": meta["title"], "year": meta.get("year"),
                              "citation": meta.get("citation")}
    return result


def answer_question(question: str, template_id: str | None = None, *, priority: int | None = None,
                    **options: Any) -> dict[str, Any]:
    """One run of the pipeline. Returns the INTERNAL result, unmasked; `present` is the way out.

    `options`: `format`, `depth`, `plain_language`, `source_first`, `year_from`,
    `year_to`, `case_uid` (a judgment the person picked), `material_text`,
    `material_uid`, `session_uid` and `follow_up`.
    """
    earlier = None
    if options.get("session_uid"):
        from Backend.study import conversation

        earlier = conversation.earlier(str(options["session_uid"]))
    result = _answer(question, template_id, earlier, priority, options)
    # Its place in the conversation, if it is kept: 1 for a first question.
    result["turn"] = int((earlier or {}).get("turn") or 0) + 1
    return result


def _answer(question: str, template_id: str | None, earlier: dict[str, Any] | None, priority: int | None,
            options: dict[str, Any]) -> dict[str, Any]:
    template = templates.resolve(template_id)
    supplied = None
    if (options.get("material_text") or "").strip() or options.get("material_uid"):
        from Backend.study import material

        supplied = material.load(options.get("material_text"), options.get("material_uid"), question)
    # A judgment the person picked; or, pressing a follow-up on an answer about
    # one judgment, that same judgment.
    case_uid = options.get("case_uid") or ((earlier or {}).get("case_uid") if options.get("follow_up") else None)
    plan = intent.plan(question, template=template, form=options.get("format"), depth=options.get("depth"),
                       plain_language=bool(options.get("plain_language")), source_first=bool(options.get("source_first")),
                       year_from=options.get("year_from"), year_to=options.get("year_to"),
                       follow_up=options.get("follow_up"), has_material=supplied is not None, earlier=earlier)
    base = {"template": template.id if template else None, "template_version": templates.VERSION,
            **plan.as_diagnostics()}
    if plan.clarify and not case_uid:
        return _ask_back(plan, question, base, kind="which_judgment", text=plan.clarify)

    _stage("retrieving")
    if plan.presentation in ("authorities", "recent"):
        return _result_set(plan, base)
    if plan.presentation == "status":
        return _status(plan, question, case_uid, base)

    evidence, how = _retrieve(question, template, plan, case_uid)
    case_bound = plan.presentation in intent.CASE_BOUND
    if case_bound and how.get("retrieval") != "judgment" and supplied is None:
        if plan.names_judgment:
            # A judgment was named and could not be identified. Writing an
            # analysis of "it" from whatever the corpus returned would be the
            # worst thing this can do.
            return _ask_back(plan, question, {**base, **how}, kind="not_identified", candidates=_candidates(plan.subject),
                             text="I could not identify that judgment beyond doubt in Madhav's database, so I have "
                                  "not written anything about it. Pick it below, give its citation, or paste the "
                                  "judgment and I will explain that.")
        # No judgment was named: this is a question about a topic.
        plan = replace(plan, presentation="concept", assumptions=plan.assumptions + (
            "No single judgment was named, so this explains the topic from the judgments found.",))
    notes: list[dict[str, Any]] = []
    if supplied is not None:
        evidence = _relabel(supplied["passages"] + [dict(e, source_class="madhav_database") for e in evidence])
        notes.append(_note(f"Based on {supplied['about']}. It was read as you supplied it and has not been authenticated."
                           + (f" Only the {supplied['used']} passages closest to your question were used, of {supplied['of']}."
                              if supplied["narrowed"] else ""), "material"))
    else:
        evidence = [dict(e, source_class=e.get("source_class") or "madhav_database") for e in evidence]
    diagnostics = {**base, **how, "presentation": plan.presentation, "evidence_count": len(evidence),
                   # A count, for diagnostics: it never blocks anything (see prompt_safety).
                   "instruction_shaped": sum(len(prompt_safety.flagged(e.get("text") or "")) for e in evidence)}

    _stage("generating")
    text, error = _generate(build_prompt(question, template, evidence, plan=plan, earlier=earlier), priority)
    if not text:
        # Never an invented answer: the passages go back so they can still be read.
        return _insufficient(
            "Answer generation is disabled on this backend." if error == "llm_disabled"
            else "The model is unavailable, so no answer was generated.",
            evidence=evidence, diagnostics={**diagnostics, "llm_error": error},
            presentation=plan.presentation, intent=plan.intent, blocks=[], removed=[], actions=[], formats=[],
            assumptions=list(plan.assumptions), limits=list(plan.limits),
            coverage=retrieval.coverage(searched_database=True, material=supplied is not None, general_knowledge=False,
                                        year_from=plan.year_from, year_to=plan.year_to))

    _stage("validating")
    parsed = study_blocks.parse(text, presentations.get(plan.presentation))
    result = _finish(plan, parsed["blocks"], evidence,
                     {**diagnostics, "block_fallbacks": parsed["fallbacks"], "sections_matched": parsed["sections_matched"]},
                     generated=True, text=text, used_material=supplied is not None, extra_notes=notes)
    if how.get("case_uid"):
        meta = retrieval.case_meta([how["case_uid"]]).get(how["case_uid"]) or {}
        result["subject_case"] = {"case_uid": how["case_uid"], "title": meta.get("title"), "year": meta.get("year"),
                                  "citation": meta.get("citation")}
    result["subject"] = plan.subject
    return result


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
        **{k: mask_case_uids(internal[k]) for k in _ANSWER_FIELDS if internal.get(k) is not None},
        **extra,
    }


def record(question: str, presented: dict[str, Any], *, job_id: str | None = None,
           session_uid: str | None = None, subject: str | None = None) -> str:
    """Keep a committed answer: a turn of a `study` session, the question and the answer in it.

    The answer, its blocks and its passages are stored with the session rather
    than left in the job record, which is pruned: History has to be able to
    reopen this long after the job is gone. A follow-up is added to the
    conversation it follows; anything else starts one. Called only behind the
    job's commit gate.
    """
    from Backend.sessions.service import add_message, create_session_with_messages

    kept = {k: presented[k] for k in _ANSWER_FIELDS if presented.get(k) is not None and k != "clarification"}
    kept["subject"] = subject or question
    if presented.get("subject_case"):
        kept["case_uid"] = presented["subject_case"].get("case_uid")
    user = {"role": "user", "content": question, "metadata": {"template": presented.get("template")}}
    assistant = {"role": "assistant", "content": presented.get("answer") or "", "evidence": presented.get("evidence") or [],
                 "metadata": {"verification": presented.get("verification"),
                              "verification_status": presented.get("verification_status"), "study": kept}}
    if session_uid:
        # One conversation. The question and its answer are two rows; a reader
        # of the conversation pairs them, and an answer with no question before
        # it is never shown.
        add_message(session_uid, "user", user["content"], None, user["metadata"])
        add_message(session_uid, "assistant", assistant["content"], assistant["evidence"], assistant["metadata"])
        return str(session_uid)
    title = " ".join(question.split())
    session = create_session_with_messages(
        title if len(title) <= 160 else title[:159].rstrip() + "…", "study",
        {"query": question, "template": presented.get("template"), "presentation": presented.get("presentation"),
         "verification_status": presented.get("verification_status"), "job_id": job_id},
        # One transaction: an answer is never on record without its question,
        # and a session is never visible before what was said in it.
        [user, assistant],
    )
    return session["session_uid"]
