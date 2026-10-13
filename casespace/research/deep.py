"""Deep research: the whole loop for one question, as one job that can be stopped and resumed.

    start(matter_uid, ...)             -> the run it will fill, before the job starts
    execute(matter_uid, run_uid, job)  -> runs inside `casespace.research.deep`
    report(matter_uid, run_uid)        -> the structured report so far, at any moment

Deep research does in sequence what a lawyer can do one piece at a time: frame
the matter, plan, search, look for similar cases and for the other side, read
how the leading results are treated, look up the matter's provisions, and
write a draft position. Each of those is the same function the single action
calls, so the report can never say more than its parts.

* **Checkpointed.** After every step the run records what that step produced.
  The report is readable while the job runs.
* **Stoppable.** Between steps the job honours a cancel. What was done stays:
  "Research stopped. Partial results are available."
* **Resumable.** Resuming a stopped or failed run starts at the first step
  that did not finish. Finished steps are not run again.
* **Partial is said.** A step that fails is recorded with its reason and the
  job goes on. The report lists what could not be completed.

The report has the specification's nineteen sections. A section this
deployment cannot fill (the statutory text, recent developments from the web,
judicial context) is present and says why it is empty. It is a structured
report of what was found, not an essay: every authority in it is a judgment in
the corpus, and the only prose Madhav wrote is the draft position, labelled as
a draft with what its check found.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any

from Backend.authz.principal import Principal
from Backend.casespace.facts import ContextError
from Backend.casespace.fields import FieldError
from Backend.casespace.research import access, coverage, discover, framing, lookups, planning, position, treatment
from Backend.casespace.research import search as research_search
from Backend.db import as_jsonb, db_cursor, fetch_one, to_jsonable

log = logging.getLogger("madhav.casespace.research")

STEPS: tuple[str, ...] = ("frame", "authorities", "similar", "contrary", "treatment", "provisions", "position")
STEP_LABELS = {"frame": "Reading what the matter records", "authorities": "Searching for authorities",
               "similar": "Looking for similar cases", "contrary": "Looking for the other side",
               "treatment": "Reading how the leading authorities are treated",
               "provisions": "Looking up the matter's provisions", "position": "Writing a draft position"}
STOPPED = "Research stopped. Partial results are available."
TREAT_TOP = 4


def _row(matter, run_uid: str) -> dict[str, Any]:
    row = fetch_one("SELECT r.id, r.run_uid::text AS run_uid, r.query, r.scope, r.result, r.status, r.incomplete, "
                    "r.created_at, r.finished_at, r.question_id, q.question_uid::text AS question_uid "
                    "FROM matter_research_runs r LEFT JOIN matter_research_questions q ON q.id = r.question_id "
                    "WHERE r.run_uid::text = %s AND r.matter_id = %s AND r.kind = 'deep'", [str(run_uid), matter.id])
    if row is None:
        raise ContextError("not_found", "That deep research run is not in this matter.", status=404)
    return dict(row)


def start(matter_uid: str, *, query: str | None = None, question_uid: str | None = None,
          options: dict[str, Any] | None = None, who: Principal | None = None) -> dict[str, Any]:
    """Make the run a deep-research job will fill. Nothing is searched here."""
    matter, p = access.writer(matter_uid, who)
    question_id = research_search._question_id(matter, question_uid)
    text = " ".join(str(query or "").split())
    if not text and question_id is not None:
        text = fetch_one("SELECT question FROM matter_research_questions WHERE id = %s", [question_id])["question"]
    if len(text) < 5:
        raise FieldError("Ask the research question.")
    options = {"write_position": True, **(options or {})}
    with db_cursor(commit=True) as cur:
        cur.execute(
            "INSERT INTO matter_research_runs (organization_id, matter_id, question_id, kind, query, plan, scope, "
            "result, status, created_by_user_id) VALUES (%s, %s, %s, 'deep', %s, %s, %s, %s, 'running', %s) "
            "RETURNING id, run_uid::text AS run_uid",
            [matter.org_id, matter.id, question_id, text, as_jsonb({"steps": list(STEPS)}),
             as_jsonb({"options": options}), as_jsonb({"steps": {}, "parts": {}}), p.user_id])
        made = dict(cur.fetchone())
        access.record(cur, matter, p, "searched", question_id=question_id, run_id=made["id"],
                      detail={"kind": "deep", "started": True})
    return {"run_uid": made["run_uid"], "query": text, "question_uid": question_uid, "status": "running",
            "steps": [{"step": s, "label": STEP_LABELS[s], "status": "pending"} for s in STEPS]}


def _save(run_id: int, result: dict[str, Any], *, status: str | None = None, incomplete: list | None = None,
          finished: bool = False, extra: dict[str, Any] | None = None) -> None:
    sets, params = ["result = %s"], [as_jsonb(result)]
    if status:
        sets.append("status = %s")
        params.append(status)
    if incomplete is not None:
        sets.append("incomplete = %s")
        params.append(as_jsonb(incomplete))
    for column, value in (extra or {}).items():
        sets.append(f"{column} = %s")
        params.append(value)
    if finished:
        sets.append("finished_at = NOW()")
    with db_cursor(commit=True) as cur:
        cur.execute(f"UPDATE matter_research_runs SET {', '.join(sets)} WHERE id = %s", [*params, run_id])


def _brief_card(card: dict[str, Any]) -> dict[str, Any]:
    return {k: card.get(k) for k in ("case_uid", "title", "court", "year", "citation", "relevance", "cited_by",
                                     "why", "passages", "references", "treatment", "why_similar", "why_different",
                                     "category", "source_class")
            if card.get(k) is not None}


def execute(matter_uid: str, run_uid: str, *, job=None) -> dict[str, Any]:
    """Do the steps that are not done yet. Called inside the job."""
    matter, p = access.writer(matter_uid)
    row = _row(matter, run_uid)
    result = dict(row.get("result") or {})
    steps: dict[str, Any] = dict(result.get("steps") or {})
    parts: dict[str, Any] = dict(result.get("parts") or {})
    options = (row.get("scope") or {}).get("options") or {}
    question_uid, text = row.get("question_uid"), row["query"]
    incomplete = [i for i in (row.get("incomplete") or []) if steps.get(i.get("part"), {}).get("status") == "failed"]

    def done(step: str, summary: dict[str, Any]) -> None:
        steps[step] = {"status": "done", "at": datetime.now(timezone.utc).isoformat(), **summary}
        _save(row["id"], {"steps": steps, "parts": parts}, status="running")

    def work(step: str) -> None:
        if step == "frame":
            frame = framing.frame(matter_uid, who=p)
            parts["frame"] = {k: frame[k] for k in ("items", "provisions", "acts", "court", "stage", "case_type",
                                                    "relief", "issues", "unsettled", "unknown")}
            parts["plan"] = planning.plan(text, frame=frame, options=options)
            done(step, {"details": len(frame["items"]), "issues": len(frame["issues"])})
        elif step == "authorities":
            found = research_search.run(matter_uid, text, question_uid=question_uid, options=options, limit=10,
                                        on_phase=None, job_uid=getattr(job, "job_uid", None), who=p)
            parts["authorities"] = {"run_uid": found["run_uid"], "total": found["total"],
                                    "results": [_brief_card(c) for c in found["results"]],
                                    "incomplete": found["incomplete"], "plan": found["plan"]}
            done(step, {"found": found["total"], "run_uid": found["run_uid"]})
        elif step == "similar":
            found = discover.similar(matter_uid, question_uid=question_uid, limit=8, who=p)
            parts["similar"] = {"run_uid": found.get("run_uid"), "total": found["total"], "reason": found.get("reason"),
                                "note": found["note"], "results": [_brief_card(c) for c in found["results"]]}
            done(step, {"found": found["total"]})
        elif step == "contrary":
            found = discover.contrary(matter_uid, query=text, question_uid=question_uid, limit=8, who=p)
            parts["contrary"] = {"run_uid": found["run_uid"], "total": found["total"], "note": found["note"],
                                 "results": [_brief_card(c) for c in found["results"]],
                                 "negative_treatment": found["negative_treatment"]}
            done(step, {"found": found["total"]})
        elif step == "treatment":
            leading = [c["case_uid"] for c in (parts.get("authorities") or {}).get("results", [])[:TREAT_TOP]]
            out = []
            for uid in leading:
                if job is not None:
                    job.checkpoint()
                seen = treatment.check(matter_uid, uid, question_uid=question_uid, limit=25, who=p)
                out.append({"case_uid": uid, "title": seen["authority"].get("title"), "status_line": seen["status_line"],
                            "counts": seen["counts"], "scope": seen["scope"],
                            "negative": seen["groups"]["negative"][:3]})
            parts["treatment"] = {"authorities": out}
            done(step, {"checked": len(out)})
        elif step == "provisions":
            out = []
            for name in ((parts.get("frame") or {}).get("provisions") or [])[:2]:
                page = lookups.provision(matter_uid, name, limit=5, who=p)
                out.append({"provision": page["provision"], "level": page["level"], "method_note": page["method_note"],
                            "total": page["judgments"]["total"], "unavailable": page["unavailable"],
                            "results": [_brief_card(c) for c in page["judgments"]["results"]]})
            parts["provisions"] = {"pages": out}
            done(step, {"provisions": len(out)})
        elif step == "position":
            if not options.get("write_position", True):
                done(step, {"skipped": True})
                return
            written = position.write(matter_uid, text, question_uid=question_uid, options=options, job=job)
            parts["position"] = {k: written.get(k) for k in ("run_uid", "status", "answer", "reason",
                                                             "verification_status", "language", "note",
                                                             "matter_frame_used")}
            done(step, {"result": written["status"], "run_uid": written["run_uid"]})

    try:
        for step in STEPS:
            if steps.get(step, {}).get("status") == "done":
                continue                             # resumed: finished work is not done again
            if job is not None:
                job.stage(step)                      # a frame for whoever is watching, and a cancellation point
            try:
                work(step)
            except Exception as exc:  # noqa: BLE001 - one part failing must not lose the rest
                if type(exc).__name__ == "JobCancelled" or getattr(exc, "code", None) in ("cancelled", "timeout"):
                    raise
                if getattr(exc, "data", None) and exc.data.get("matter_content"):
                    reason = str(getattr(exc, "detail", "")) or "The model on this deployment is not available."
                else:
                    reason = exc.message if isinstance(exc, ContextError) else str(exc) if isinstance(
                        exc, FieldError) else "This part could not be completed."
                    log.warning("deep research step %s failed: %s", step, type(exc).__name__)
                steps[step] = {"status": "failed", "at": datetime.now(timezone.utc).isoformat(), "reason": reason}
                incomplete = [i for i in incomplete if i.get("part") != step] + [
                    {"part": step, "label": STEP_LABELS[step], "reason": reason}]
                _save(row["id"], {"steps": steps, "parts": parts}, status="running", incomplete=incomplete)
    except BaseException as exc:
        if type(exc).__name__ == "JobCancelled" or getattr(exc, "code", None) == "cancelled":
            _save(row["id"], {"steps": steps, "parts": parts, "stopped": STOPPED}, status="cancelled",
                  incomplete=incomplete, finished=True)
        raise
    status = "partial" if incomplete else "complete"
    block = coverage.build(["supreme_court_judgments", "citation_treatment"], incomplete=incomplete)
    ids = [c["case_uid"] for c in (parts.get("authorities") or {}).get("results", [])]
    _save(row["id"], {"steps": steps, "parts": parts}, status=status, incomplete=incomplete, finished=True,
          extra={"coverage": as_jsonb(block), "result_ids": as_jsonb(ids),
                 "ranking_version": research_search.RANKING_VERSION})
    try:
        from Backend.notifications.service import notify

        notify("case-update", "Deep research finished" if status == "complete" else "Deep research finished in part",
               body="A research report is ready to read." if status == "complete" else
               f"{len(incomplete)} part{'s' if len(incomplete) != 1 else ''} could not be completed. The rest is "
               "ready to read.",
               href=f"/workspace/cases/{matter.uid}", entity_type="workspace_matter", entity_uid=str(matter.uid),
               organization_id=int(matter.org_id), user_id=p.user_id, dedupe=False)
    except Exception:  # noqa: BLE001 - telling someone must not undo the work
        log.info("deep research: the completion notice could not be written")
    return report(matter_uid, run_uid, who=p)


def _section(key: str, title: str, *, available: bool = True, reason: str | None = None, **content: Any) -> dict:
    return {"key": key, "title": title, "available": available, "reason": reason, **content}


def report(matter_uid: str, run_uid: str, *, who: Principal | None = None) -> dict[str, Any]:
    """The report as it stands: nineteen sections, each filled, pending, or saying why it cannot be."""
    matter, p = access.reader(matter_uid, who)
    row = _row(matter, run_uid)
    result = row.get("result") or {}
    steps, parts = result.get("steps") or {}, result.get("parts") or {}
    running = row["status"] == "running"

    def state(step: str) -> tuple[bool, str | None]:
        s = steps.get(step) or {}
        if s.get("status") == "done":
            return True, None
        if s.get("status") == "failed":
            return False, s.get("reason")
        return False, "Not reached yet." if running else "Not reached: the research was stopped before this part."

    frame, auth, sim, con = parts.get("frame") or {}, parts.get("authorities") or {}, parts.get("similar") or {}, \
        parts.get("contrary") or {}
    treat, prov, pos = parts.get("treatment") or {}, parts.get("provisions") or {}, parts.get("position") or {}
    ok_f, why_f = state("frame")
    ok_a, why_a = state("authorities")
    ok_s, why_s = state("similar")
    ok_c, why_c = state("contrary")
    ok_t, why_t = state("treatment")
    ok_p, why_p = state("provisions")
    ok_w, why_w = state("position")
    block = coverage.build(["supreme_court_judgments"] + (["citation_treatment"] if ok_t else []),
                           incomplete=row.get("incomplete") or [])
    absent = {n["source"]: n["reason"] for n in block["not_searched"]}
    sections = [
        _section("question", "Research question", text=row["query"]),
        _section("scope", "Scope", searched=block["searched"], not_searched=block["not_searched"],
                 plan=(parts.get("plan") or {}).get("strategy"),
                 assumptions=(parts.get("plan") or {}).get("assumptions") or []),
        _section("case_context", "Case context used", available=ok_f, reason=why_f, items=frame.get("items") or [],
                 unsettled=frame.get("unsettled") or [], unknown=frame.get("unknown") or [],
                 note="Forum, stage and provisions only. No party name and no document text was used to search."),
        _section("overview", "Executive research overview", available=ok_w and pos.get("status") == "ok",
                 reason=why_w or pos.get("reason"), text=pos.get("answer") or "",
                 verification_status=pos.get("verification_status"), language=pos.get("language"),
                 note=pos.get("note"), category="ai_summary"),
        _section("statutory_framework", "Statutory framework", available=False,
                 reason=absent.get("statute_text"), provisions=frame.get("provisions") or []),
        _section("binding_authorities", "Supreme Court authorities", available=ok_a, reason=why_a,
                 items=auth.get("results") or [], total=auth.get("total"),
                 note="Decisions of the Supreme Court of India found for this question. Whether and how each "
                      "bears on this matter is for the lawyer."),
        _section("persuasive_authorities", "Other authorities", available=False,
                 reason=absent.get("high_court_judgments")),
        _section("similar_cases", "Similar cases", available=ok_s and not sim.get("reason"),
                 reason=why_s or sim.get("reason"), items=sim.get("results") or [], note=sim.get("note")),
        _section("contrary_authorities", "Contrary authorities", available=ok_c, reason=why_c,
                 items=con.get("results") or [], negative_treatment=con.get("negative_treatment") or [],
                 note=con.get("note")),
        _section("judicial_context", "Judicial context", available=False,
                 reason="No statistics are offered: the bench is recorded for too few judgments in this corpus, "
                        "and no outcome is recorded."),
        _section("authority_treatment", "Authority treatment", available=ok_t, reason=why_t,
                 items=treat.get("authorities") or [],
                 note="Read from citing paragraphs in this corpus. Each finding is a passage to read."),
        _section("recent_developments", "Recent developments", available=False, reason=absent.get("web")
                 or "Recent developments outside the corpus were not searched.",
                 corpus_latest=block["corpus"].get("latest_judgment")),
        _section("application", "Application to this matter", available=False,
                 reason="Compare an authority with this matter from its own page. A comparison is made one "
                        "judgment at a time, so that each point can be traced to a passage."),
        _section("distinctions", "Material distinctions", available=ok_s and bool(sim.get("results")),
                 reason=why_s or sim.get("reason"),
                 items=[{"case_uid": c["case_uid"], "title": c.get("title"), "why_different": c.get("why_different")}
                        for c in (sim.get("results") or [])[:5]]),
        _section("unresolved", "Unresolved questions",
                 items=[i["reason"] and f"{i['label']}: {i['reason']}" for i in row.get("incomplete") or []]
                 + [f"{n['label']}: {n['reason']}" for n in block["not_searched"]]),
        _section("review_first", "Suggested authorities for review", available=ok_a, reason=why_a,
                 items=[{"case_uid": c["case_uid"], "title": c.get("title"), "citation": c.get("citation"),
                         "why": c.get("why")} for c in (auth.get("results") or [])[:5]],
                 note="Recommended for first review, by how they were found. Not a ranking of strength."),
        _section("coverage", "Research coverage", **{k: block[k] for k in ("searched", "not_searched", "limits",
                                                                          "incomplete", "as_of")}),
        _section("sources", "Source list", available=ok_a,
                 items=[{"case_uid": c["case_uid"], "title": c.get("title"), "citation": c.get("citation"),
                         "court": c.get("court"), "year": c.get("year"), "source_class": "primary"}
                        for part in (auth, sim, con) for c in part.get("results") or []]),
        _section("trail", "Research trail",
                 items=[{"step": s, "label": STEP_LABELS[s], **(steps.get(s) or {"status": "pending"})}
                        for s in STEPS],
                 runs={k: v.get("run_uid") for k, v in (("authorities", auth), ("similar", sim), ("contrary", con),
                                                        ("position", pos)) if v.get("run_uid")}),
    ]
    return to_jsonable({
        "run_uid": row["run_uid"], "query": row["query"], "question_uid": row.get("question_uid"),
        "status": row["status"], "message": STOPPED if row["status"] == "cancelled" else None,
        "started_at": row["created_at"], "finished_at": row.get("finished_at"),
        "steps": [{"step": s, "label": STEP_LABELS[s], **(steps.get(s) or {"status": "pending"})} for s in STEPS],
        "can_resume": row["status"] in ("cancelled", "partial", "failed") and access.may_edit(matter, p),
        "sections": sections, "incomplete": row.get("incomplete") or [], "coverage": block,
        "provisions": prov.get("pages") or [], "provisions_available": ok_p, "provisions_reason": why_p,
    })
