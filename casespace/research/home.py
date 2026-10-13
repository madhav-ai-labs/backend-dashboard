"""The research home of a matter: not an empty search box.

    home(matter_uid) -> what Madhav understands, the questions, what needs attention, what is saved

Opening research in a matter shows where the research stands before anything
is typed: the forum, stage and provisions the matter records (each with its
source), the open questions, and a short list of things worth a look.

`attention` is that list. Each line is a count of something that is there
(saved authorities whose treatment has not been checked, a question with no
search, research that may be stale), written as a recommendation. None of it
says anything about the law or about how the case will go.
"""
from __future__ import annotations

from typing import Any

from Backend.authz.principal import Principal
from Backend.casespace.research import access, coverage, framing, questions
from Backend.db import fetch_all, fetch_one, to_jsonable


def _plural(n: int, one: str, many: str) -> str:
    return f"{n} {one if n == 1 else many}"


def home(matter_uid: str, *, who: Principal | None = None) -> dict[str, Any]:
    matter, p = access.reader(matter_uid, who)
    frame = framing.frame(matter_uid, who=p)
    listed = questions.listing(matter_uid, status="active", limit=100, who=p)
    qs = listed["results"]
    row = fetch_one(
        "SELECT (SELECT max(created_at) FROM matter_research_runs WHERE matter_id = %s) AS last_run, "
        "(SELECT count(*) FROM matter_research_runs WHERE matter_id = %s) AS runs",
        [matter.id, matter.id]) or {}
    saved = fetch_all(
        "SELECT i.kind, i.state, i.stance, i.case_uid, i.verification -> 'parts' ->> 'treatment' AS treatment "
        "FROM matter_research_items i WHERE i.matter_id = %s AND i.state <> 'archived' "
        "AND (i.visibility = 'matter' OR i.created_by_user_id = %s)", [matter.id, p.user_id])
    authorities = [s for s in saved if s["kind"] == "authority" and s["state"] == "saved"]
    checked = {r["cited_case_uid"] for r in fetch_all(
        "SELECT DISTINCT cited_case_uid FROM authority_treatment_checks WHERE cited_case_uid = ANY(%s)",
        [[a["case_uid"] for a in authorities if a["case_uid"]]])} if authorities else set()
    unchecked = [a for a in authorities if a["case_uid"] not in checked]
    unassessed = [a for a in authorities if a["stance"] == "unassessed"]
    contrary_run = {r["question_id"] for r in fetch_all(
        "SELECT DISTINCT question_id FROM matter_research_runs WHERE matter_id = %s AND kind = 'contrary'",
        [matter.id])}
    with_authorities = fetch_all(
        "SELECT DISTINCT q.id, q.question_uid::text AS question_uid FROM matter_research_questions q "
        "JOIN matter_research_items i ON i.question_id = q.id AND i.kind = 'authority' AND i.state = 'saved' "
        "WHERE q.matter_id = %s AND q.status <> 'archived'", [matter.id])
    no_contrary = [q for q in with_authorities if q["id"] not in contrary_run]

    attention: list[dict[str, Any]] = []
    stale = [q for q in qs if q["stale"]]
    if stale:
        attention.append({"kind": "stale", "count": len(stale),
                          "text": f"Research on {_plural(len(stale), 'question', 'questions')} may be stale. "
                                  "Review recent developments."})
    review = [q for q in qs if q["status"] == "review_needed"]
    if review:
        attention.append({"kind": "review_needed", "count": len(review),
                          "text": f"{_plural(len(review), 'question is', 'questions are')} marked for review."})
    if no_contrary:
        attention.append({"kind": "contrary_not_checked", "count": len(no_contrary),
                          "text": f"Contrary authorities have not been looked for on "
                                  f"{_plural(len(no_contrary), 'question', 'questions')} with saved authorities."})
    if unchecked:
        attention.append({"kind": "treatment_not_checked", "count": len(unchecked),
                          "text": f"The treatment of {_plural(len(unchecked), 'saved authority', 'saved authorities')} "
                                  f"has not been checked."})
    if unassessed:
        attention.append({"kind": "unassessed", "count": len(unassessed),
                          "text": f"{_plural(len(unassessed), 'saved authority has', 'saved authorities have')} "
                                  "not been marked as supporting, opposing or neutral."})
    unsearched = [q for q in qs if not q["runs"]]
    if unsearched:
        attention.append({"kind": "not_researched", "count": len(unsearched),
                          "text": f"{_plural(len(unsearched), 'question has', 'questions have')} not been "
                                  "researched yet."})
    asked = {questions.normalise(q["question"]) for q in qs}
    open_issues = [i for i in frame["issues"] if questions.normalise(i["title"]) not in asked]
    if open_issues:
        attention.append({"kind": "issue_without_question", "count": len(open_issues),
                          "text": f"{_plural(len(open_issues), 'open issue has', 'open issues have')} no research "
                                  "question yet."})

    by_status = listed["by_status"]
    return to_jsonable({
        "matter_uid": matter.uid,
        "header": {"court": frame["court"], "stage": frame["stage"], "case_type": frame["case_type"],
                   "legal_areas": frame["acts"], "last_research": row.get("last_run"),
                   "searches": int(row.get("runs") or 0),
                   "freshness": "may_be_stale" if stale else ("current" if row.get("last_run") else "none")},
        # What Madhav understands, each with how it is known and its source.
        "understanding": {"items": frame["items"], "issues": frame["issues"], "unsettled": frame["unsettled"],
                          "unknown": frame["unknown"], "readable": frame["readable"]},
        "questions": {"active": [q for q in qs if q["status"] in ("open", "researching")][:10],
                      "review_needed": review[:10],
                      "recently_settled": [q for q in qs if q["status"] in ("sufficient_for_now", "resolved")][:5],
                      "by_status": by_status, "total": listed["total"]},
        "issues_without_question": open_issues,
        # Recommendations, most pressing first. Never assertions about the law.
        "attention": attention,
        "saved": {"authorities": len(authorities),
                  "by_stance": {s: sum(1 for a in authorities if a["stance"] == s)
                                for s in ("supporting", "opposing", "neutral", "unassessed")},
                  "set_aside": sum(1 for s in saved if s["state"] == "rejected"),
                  "notes": sum(1 for s in saved if s["kind"] == "note" and s["state"] == "saved"),
                  "other": sum(1 for s in saved if s["kind"] not in ("authority", "note") and s["state"] == "saved")},
        "coverage": coverage.build([]),
        "may_edit": access.may_edit(matter, p),
    })
