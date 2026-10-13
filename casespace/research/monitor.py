"""Keeping research current: has anything appeared since a question was last researched?

    check(matter_uid)  -> review prompts: new judgments for a saved search, new treatment of a saved authority

Research goes stale quietly. This looks again, on request, at two things:

* **each active question's last search**, run again exactly as it was planned
  then, and compared with what it found then. A judgment that is in the list
  now and was not before is new to this research;
* **each saved authority's treatment**, by reading citing judgments that have
  not been read yet. A word of contrary treatment that was not there before is
  worth a look.

What it produces are **prompts to review**, in the specification's words:
"Existing research may need review because new authority was identified."
It changes nothing else. A lawyer's adopted position is never rewritten, a
question's status is never moved, and nothing is saved or set aside for them.

It runs when a lawyer asks. There is no background schedule: a matter's
research is read as a person, and the platform acting for itself reads no
matter.
"""
from __future__ import annotations

from typing import Any

from Backend.authz.principal import Principal
from Backend.casespace.research import access, coverage, framing, treatment
from Backend.casespace.research import search as research_search
from Backend.db import as_jsonb, db_cursor, fetch_all, to_jsonable

PROMPT = "Existing research may need review because new authority was identified."
TREATMENT_PROMPT = "Existing research may need review because later treatment of a saved authority was identified."
MAX_QUESTIONS = 20
MAX_AUTHORITIES = 12


def check(matter_uid: str, *, on_phase=None, who: Principal | None = None) -> dict[str, Any]:
    matter, p = access.writer(matter_uid, who)
    frame = framing.frame(matter_uid, who=p)
    prompts: list[dict[str, Any]] = []
    incomplete: list[dict[str, Any]] = []
    looked = 0
    questions = fetch_all(
        "SELECT q.id, q.question_uid::text AS question_uid, q.question, q.conclusion_status FROM "
        "matter_research_questions q WHERE q.matter_id = %s AND q.status <> 'archived' ORDER BY q.updated_at DESC "
        "LIMIT %s", [matter.id, MAX_QUESTIONS])
    for q in questions:
        last = fetch_all("SELECT plan, result_ids, created_at FROM matter_research_runs WHERE question_id = %s "
                         "AND kind = 'search' AND status IN ('complete', 'partial') ORDER BY id DESC LIMIT 1",
                         [q["id"]])
        if not last:
            continue
        looked += 1
        plan = {**last[0]["plan"], "routes": [dict(r) for r in last[0]["plan"].get("routes") or []]}
        try:
            ranked, missed = research_search._rank(plan, on_phase)
        except Exception as exc:  # noqa: BLE001
            if type(exc).__name__ == "JobCancelled" or getattr(exc, "code", None) in ("cancelled", "timeout"):
                raise
            incomplete.append({"part": "search", "question_uid": q["question_uid"],
                               "reason": "This question's search could not be run again."})
            continue
        incomplete += [{**m, "question_uid": q["question_uid"]} for m in missed]
        before = set(last[0]["result_ids"] or [])
        fresh = [e for e in ranked if e["case_uid"] not in before][:5]
        if fresh:
            prompts.append({
                "kind": "new_authority", "question_uid": q["question_uid"], "question": q["question"],
                "message": PROMPT, "since": last[0]["created_at"], "category": "research_lead",
                "position_adopted": q["conclusion_status"] == "user_confirmed",
                "new": research_search.cards(matter, p, fresh, frame)})
    saved = fetch_all(
        "SELECT DISTINCT i.case_uid, i.title FROM matter_research_items i WHERE i.matter_id = %s "
        "AND i.kind = 'authority' AND i.state = 'saved' AND i.case_uid IS NOT NULL "
        "AND (i.visibility = 'matter' OR i.created_by_user_id = %s) LIMIT %s", [matter.id, p.user_id, MAX_AUTHORITIES])
    negative = list(treatment.GROUPS["negative"])
    for item in saved:
        had = {(r["citing_case_uid"], r["relation"]) for r in fetch_all(
            "SELECT citing_case_uid, relation FROM authority_treatments WHERE cited_case_uid = %s "
            "AND relation = ANY(%s)", [item["case_uid"], negative])}
        done = treatment.read(item["case_uid"], limit=15)
        if not done["read"]:
            continue
        now = fetch_all("SELECT citing_case_uid, relation, strength, passage, paragraph_number FROM "
                        "authority_treatments WHERE cited_case_uid = %s AND relation = ANY(%s)",
                        [item["case_uid"], negative])
        added = [r for r in now if (r["citing_case_uid"], r["relation"]) not in had]
        if added:
            names = research_search.case_meta([r["citing_case_uid"] for r in added])
            prompts.append({
                "kind": "new_treatment", "case_uid": item["case_uid"], "title": item["title"],
                "message": TREATMENT_PROMPT, "category": "research_lead",
                "found": [{"relation": r["relation"], "label": treatment.LABELS[r["relation"]],
                           "strength": r["strength"], "paragraph_number": r["paragraph_number"],
                           "passage": r["passage"],
                           "by": {"case_uid": r["citing_case_uid"],
                                  "title": names.get(r["citing_case_uid"], {}).get("title"),
                                  "year": names.get(r["citing_case_uid"], {}).get("year")}} for r in added[:5]]})
    block = coverage.build(["supreme_court_judgments", "citation_treatment"], incomplete=incomplete)
    with db_cursor(commit=True) as cur:
        cur.execute(
            "INSERT INTO matter_research_runs (organization_id, matter_id, kind, query, coverage, result_ids, result, "
            "incomplete, status, created_by_user_id, finished_at) VALUES (%s, %s, 'monitor', %s, %s, %s, %s, %s, %s, "
            "%s, NOW()) RETURNING id, run_uid::text AS run_uid",
            [matter.org_id, matter.id, "Is this matter's research still current?", as_jsonb(block),
             as_jsonb([c["case_uid"] for pr in prompts for c in pr.get("new", [])]),
             as_jsonb({"prompts": len(prompts), "questions_checked": looked, "authorities_checked": len(saved)}),
             as_jsonb(incomplete), "partial" if incomplete else "complete", p.user_id])
        made = dict(cur.fetchone())
        access.record(cur, matter, p, "searched", run_id=made["id"],
                      detail={"kind": "monitor", "prompts": len(prompts)})
    return to_jsonable({
        "run_uid": made["run_uid"], "prompts": prompts, "questions_checked": looked,
        "authorities_checked": len(saved),
        "nothing_new": None if prompts else "Nothing new was identified within the sources searched. That is "
                                            "not a finding that nothing has changed: see what was not searched.",
        "unchanged": "No position, status or saved item was changed. These are prompts to review.",
        "coverage": block, "incomplete": incomplete,
    })
