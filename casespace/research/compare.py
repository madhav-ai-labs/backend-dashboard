"""Compare a judgment with this matter.

    table(matter_uid, case_uid)             what can be set side by side from what is recorded: no model
    analyse(matter_uid, case_uid, job=...)  Madhav's reading of similarities and differences, inside a job

Two parts, kept apart.

**The table** is facts on both sides: the court, the Acts each involves, the
year, the stage. Where one side is not recorded it says so. The judgment's
stage, relief and outcome are never recorded in this corpus, so those rows say
"read from the judgment", not a guess.

**The analysis** is written by the model from the judgment's own passages and
this matter's recorded details, and is labelled as Madhav's comparison. Its
two headings are the specification's: *Potentially relevant similarities* and
*Material differences to review*. It is told not to say how this matter will
be decided, and the wording check marks it if it does. The matter's details
reach the model as a context pack (task `compare`), which decides and records
where the prompt may go.

Neither part says "therefore your case will get the same result".
"""
from __future__ import annotations

import logging
from typing import Any

from Backend.authz import guard, resources as res
from Backend.authz.principal import Principal
from Backend.casespace import context as cs_context, facts, scope as cs_scope
from Backend.casespace.facts import ContextError
from Backend.casespace.research import access, coverage, framing, language
from Backend.casespace.research import search as research_search
from Backend.db import as_jsonb, db_cursor, to_jsonable
from Backend.llm import prompt_safety

log = logging.getLogger("madhav.casespace.research")

PROMPT_VERSION = "matter-research-compare-1"
HEADINGS = ("Potentially relevant similarities", "Material differences to review", "What to read in the judgment")
NOT_RECORDED = "Not recorded in this corpus. Read it from the judgment."
NOTE = ("This is Madhav's comparison, for a lawyer to weigh. It does not say how this matter will be decided.")

INSTRUCTIONS = "\n".join([
    "Compare the JUDGMENT's passages with what is recorded about THE MATTER.",
    "Use exactly these headings, in this order:",
    *[f"## {h}" for h in HEADINGS],
    "",
    "Rules:",
    "- Under the first two headings write short points. End each point about the judgment with the label of the "
    "passage it rests on, such as [E1]. End each point about the matter with the label of the recorded fact or "
    "passage it rests on, such as [F2] or [D1].",
    "- Say only what the passages and the recorded details state. If the matter's details do not say enough to "
    "compare a point, say that.",
    "- Do not say that the judgment applies, binds, or decides this matter. Do not predict any result.",
    "- Under the third heading name the paragraphs a lawyer should read in full.",
])


def table(matter_uid: str, case_uid: str, *, who: Principal | None = None) -> dict[str, Any]:
    matter, p = access.reader(matter_uid, who)
    meta = research_search.case_meta([case_uid]).get(case_uid)
    if meta is None:
        raise ContextError("not_found", "That judgment is not in the corpus on this deployment.", status=404)
    frame = framing.frame(matter_uid, who=p)
    refs = research_search.references([case_uid]).get(case_uid, [])
    theirs = [r["name"] for r in refs if r["type"] == "act"]
    ours = frame.get("acts") or []
    shared = [a for a in theirs if a in ours]

    def row(dimension: str, mine: Any, judgment: Any, note: str | None = None) -> dict[str, Any]:
        return {"dimension": dimension, "matter": mine, "judgment": judgment, "note": note}

    rows = [
        row("Court", frame.get("court") or "Not recorded for this matter.", meta.get("court"),
            None if not frame.get("court") or str(meta.get("court") or "").casefold() in str(frame["court"]).casefold()
            else "A different court. Whether and how its decision bears on this matter is for the lawyer."),
        row("Provisions", frame.get("provisions") or "Not recorded for this matter.",
            [r["name"] for r in refs] or "None recorded for this judgment.",
            ("Both involve the " + ", ".join(shared) + ". References are recorded by Act, not by section: check "
             "that the same section is in issue.") if shared else
            "No Act is recorded on both sides. That may be a gap in what is recorded, not a difference."),
        row("Stage", frame.get("stage") or "Not recorded for this matter.", NOT_RECORDED),
        row("Relief sought", frame.get("relief") or "Not recorded for this matter.", NOT_RECORDED),
        row("Year", None, meta.get("year"), "The law and the procedure may have changed since."
            if meta.get("year") else None),
        row("Outcome", "Not yet decided.", NOT_RECORDED),
    ]
    return to_jsonable({
        "case_uid": case_uid, "authority": meta, "rows": rows, "shared_acts": shared,
        "only_in_judgment": [a for a in theirs if a not in shared][:6],
        "only_in_matter": [a for a in ours if a not in shared],
        "unsettled": frame.get("unsettled") or [],
        "headings": {"similarities": "Potentially relevant similarities",
                     "differences": "Material differences to review"},
        "note": "This table sets recorded facts side by side. It draws no conclusion from them.",
        "coverage": coverage.build(["supreme_court_judgments"]),
        "may_analyse": access.may_edit(matter, p),
    })


def _matter_pack(matter_uid: str, tenant) -> cs_context.ContextPack | None:
    """What the matter records, for a comparison: its details, and the passages
    of its own documents if the person may read them."""
    for task in ("compare", "research_frame"):
        try:
            scope = cs_scope.for_job(tenant, {"matter_uid": matter_uid}, task)
        except guard.AccessDenied:
            continue
        known: list[dict[str, Any]] = []
        if guard.check("section.view", res.section(scope.matter, facts.SECTION), who=scope.principal).allowed:
            known, _conflicting = facts.for_task(scope)
        return cs_context.assemble(scope, facts=known)
    return None


def analyse(matter_uid: str, case_uid: str, *, question_uid: str | None = None, focus: str | None = None,
            job=None) -> dict[str, Any]:
    """Madhav's comparison, checked and kept as a run. Called inside a job."""
    from Backend.casespace.research.position import _generate
    from Backend.rag.hallucination_guard import guard_answer
    from Backend.rag.verification_report import build_verification_report
    from Backend.research import archive
    from Backend.research import context as research_context
    from Backend.research.retrieval import retrieve_evidence

    matter, p = access.writer(matter_uid)
    question_id = research_search._question_id(matter, question_uid)
    side = table(matter_uid, case_uid, who=p)
    meta = side["authority"]

    def stage(name: str) -> None:
        if job is not None:
            job.stage(name)

    stage("retrieving")
    pack = _matter_pack(matter_uid, job.tenant) if job is not None else None
    wanted = " ".join(x for x in (focus, " ".join(side["shared_acts"]), "facts issue holding reasons") if x)
    passages = retrieve_evidence(case_uid, wanted, None, limit=6).get("passages") or []
    evidence = [{"evidence_id": f"E{i}", "case_uid": case_uid, "case_title": meta.get("title"),
                 "court_name": meta.get("court"), "judgment_year": meta.get("year"), "citation": meta.get("citation"),
                 "paragraph_number": x.get("paragraph_number"), "page_number": x.get("page_start"),
                 "text": " ".join(str(x.get("text") or "").split())}
                for i, x in enumerate(passages, start=1) if x.get("text")]
    answer, error, verification, wording, model_name = "", None, {}, None, None
    if pack is None or pack.empty:
        error = "nothing_recorded"
    elif not evidence:
        error = "no_passages"
    else:
        stage("generating")
        lines = ["TASK", INSTRUCTIONS, "", prompt_safety.RULE, ""]
        if focus:
            lines += ["FOCUS", " ".join(str(focus).split())[:400], ""]
        lines += ["THE MATTER", pack.render(rule=False), "", "JUDGMENT",
                  f"{meta.get('title')}" + (f"; {meta['citation']}" if meta.get("citation") else ""),
                  prompt_safety.fence("\n\n".join(
                      f"[{e['evidence_id']}]" + (f" paragraph {e['paragraph_number']}" if e.get("paragraph_number")
                                                  is not None else "") + "\n" + research_context._compact(e["text"])
                      for e in evidence), "evidence")]
        answer, error = _generate("\n".join(lines), job, getattr(job, "gate_priority", None))
    if answer:
        stage("validating")
        # The matter's own facts and passages are sources here too.
        sources = evidence + [{"evidence_id": f["label"], "text": f"{f['name']}: {f['value']}"} for f in pack.facts] \
            + [{"evidence_id": x["label"], "text": x["text"]} for x in pack.passages]
        guarded = guard_answer(answer, sources)
        answer = guarded["answer"]
        verification = build_verification_report(answer, sources, guarded=guarded)
        wording = language.review(answer, sources)
        model_name = archive.model_version()
    reasons = {"nothing_recorded": "Nothing is recorded about this matter that you may read, so there is nothing "
                                   "to compare the judgment with.",
               "no_passages": "No passages of this judgment could be retrieved.",
               "llm_disabled": "Writing with the model is switched off on this deployment. The table is still there.",
               "model_unavailable": "The model is not available right now. The table is still there.",
               "model_interrupted": "The model stopped part-way, so nothing was kept. The table is still there."}
    status = "ok" if answer else "insufficient_evidence"
    result = {"status": status, "answer": answer, "reason": None if answer else reasons.get(error or "", reasons[
        "model_unavailable"]), "verification_status": (verification or {}).get("verification_status")
        or ("insufficient_evidence" if not answer else "unverified"), "verification": verification,
        "language": wording, "category": "comparison", "note": NOTE,
        "evidence": [{k: e[k] for k in ("evidence_id", "paragraph_number", "page_number", "text")} for e in evidence],
        "matter_sources": pack.sources() if pack is not None else [], "table": side["rows"]}
    block = coverage.build(["supreme_court_judgments", "matter_documents"] if pack is not None and pack.passages
                           else ["supreme_court_judgments"])
    if job is not None:
        job.before_commit()
    with db_cursor(commit=True) as cur:
        cur.execute(
            "INSERT INTO matter_research_runs (organization_id, matter_id, question_id, kind, query, plan, scope, "
            "coverage, model_name, prompt_version, result_ids, result, incomplete, status, job_uid, "
            "created_by_user_id, finished_at) VALUES (%s, %s, %s, 'compare', %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, "
            "%s, %s, NOW()) RETURNING id, run_uid::text AS run_uid, created_at",
            [matter.org_id, matter.id, question_id, case_uid, as_jsonb({"headings": list(HEADINGS)}),
             as_jsonb({"case_uid": case_uid, "focus": bool(focus)}), as_jsonb(block), model_name, PROMPT_VERSION,
             as_jsonb([case_uid]), as_jsonb(result),
             as_jsonb([] if answer else [{"part": "analysis", "reason": result["reason"]}]),
             "complete" if answer else "partial", getattr(job, "job_uid", None), p.user_id])
        made = dict(cur.fetchone())
        access.record(cur, matter, p, "compared", question_id=question_id, run_id=made["id"], case_uid=case_uid,
                      detail={"status": status})
    return to_jsonable({"run_uid": made["run_uid"], "case_uid": case_uid, "authority": meta, **result,
                        "coverage": block, "model_name": model_name, "prompt_version": PROMPT_VERSION})
