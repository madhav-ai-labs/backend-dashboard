"""Looking further: authorities that may point the other way, and cases that resemble the matter.

    contrary(matter_uid, query=..., question_uid=...)   "Contrary authorities": a search for the other side
    similar(matter_uid, ...)                             judgments close to what the matter records

Both are searches of the same corpus by the same engine (`search.py`), kept as
runs, with coverage. What differs is what is asked for and how the result is
described.

**Contrary authorities.** This corpus does not record how a judgment came out,
so "find cases that went the other way" cannot be looked up. What can be done
is to search for the same point alongside the words a court uses when it
refuses, rejects or declines, and to add the judgments already read as
treating a saved authority negatively. Each result says exactly that: which
words were found, and that whether it reaches a different conclusion must be
read. Nothing here says a contrary authority is wrong, or that the absence of
one means none exists.

**Similar cases.** The matter's recorded details (its provisions, stage, case
type, and what is alleged) are compared by meaning with passages of judgments,
on this machine. Every result says why it resembles the matter and why it
differs, from facts: the same Act, a different court, a decision of another
decade. Similarity is a reason to read a judgment sooner. It is not evidence
of how this matter will go, and the result says so.
"""
from __future__ import annotations

import re
from typing import Any

from Backend.authz import guard, resources as res
from Backend.authz.principal import Principal
from Backend.casespace import facts, scope as cs_scope
from Backend.casespace.fields import FieldError
from Backend.casespace.research import access, coverage, framing, planning
from Backend.casespace.research import search as research_search
from Backend.casespace.research import treatment
from Backend.db import as_jsonb, db_cursor, fetch_all, fetch_one, to_jsonable

#: Words a court uses on the other side of each outcome.
OPPOSITE: dict[str, tuple[str, ...]] = {
    "granted": ("refused", "rejected", "declined", "not entitled", "dismissed"),
    "refused": ("granted", "allowed", "entitled", "set aside the refusal"),
}
#: With no outcome named, the words of a different conclusion in general.
DIFFERENT: tuple[str, ...] = ("rejected the contention", "not maintainable", "declined", "contrary view",
                              "cannot be accepted")
_OUTCOME_WORDS = re.compile(r"\b(?:was |is |were |be |been )?(?:" + "|".join(
    w for words in planning.OUTCOMES.values() for w in words) + r")\b", re.IGNORECASE)
SIMILARITY_NOTE = ("Similarity is a reason to read a judgment sooner. It is not evidence of how this matter will be "
                   "decided.")
CONTRARY_NOTE = ("These judgments contain the point together with words of a different conclusion. Whether any of "
                 "them reaches one must be read. Finding none here is not a finding that no contrary authority exists.")


def _keep_run(matter, p, kind: str, query: str, plan: dict, ranked: list, incomplete: list, block: dict,
              question_id: int | None, extra: dict[str, Any] | None = None) -> dict:
    with db_cursor(commit=True) as cur:
        cur.execute(
            "INSERT INTO matter_research_runs (organization_id, matter_id, question_id, kind, query, plan, scope, "
            "coverage, ranking_version, result_ids, result, incomplete, status, created_by_user_id, finished_at) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, NOW()) "
            "RETURNING id, run_uid::text AS run_uid, created_at",
            [matter.org_id, matter.id, question_id, kind, query[:1000], as_jsonb(plan),
             as_jsonb({"filters": plan.get("filters") or {}}), as_jsonb(block), research_search.RANKING_VERSION,
             as_jsonb([e["case_uid"] for e in ranked]), as_jsonb({"ranked": ranked, **(extra or {})}),
             as_jsonb(incomplete), "partial" if incomplete else "complete", p.user_id])
        made = dict(cur.fetchone())
        access.record(cur, matter, p, "searched", question_id=question_id, run_id=made["id"],
                      detail={"kind": kind, "results": len(ranked), "incomplete": len(incomplete)})
        if question_id is not None:
            cur.execute("UPDATE matter_research_questions SET last_researched_at = NOW(), updated_at = NOW() "
                        "WHERE id = %s", [question_id])
    return made


def contrary(matter_uid: str, *, query: str | None = None, question_uid: str | None = None, limit: int = 20,
             on_phase=None, who: Principal | None = None) -> dict[str, Any]:
    matter, p = access.writer(matter_uid, who)
    question_id = research_search._question_id(matter, question_uid)
    text = " ".join(str(query or "").split())
    if not text and question_id is not None:
        text = fetch_one("SELECT question FROM matter_research_questions WHERE id = %s", [question_id])["question"]
    if len(text) < 3:
        raise FieldError("Say what point to look for the other side of.")
    dims = planning.understand(text)
    point = " ".join(_OUTCOME_WORDS.sub(" ", planning.core(text)).split())
    words: list[str] = []
    for outcome in dims["desired_outcome"]:
        words += [w for w in OPPOSITE.get(outcome, ()) if w not in words]
    words = (words or list(DIFFERENT))[:4]
    frame = framing.frame(matter_uid, who=p)
    plan = {"version": planning.PLAN_VERSION, "question": text, "searched_as": point, "dimensions": dims,
            "filters": {k: v for k, v in (("year_from", dims["year_from"]), ("year_to", dims["year_to"])) if v},
            "routes": [{"route": "keyword", "label": f"The point, with “{w}”", "query": f"{point} {w}",
                        "opposite_word": w} for w in words],
            "not_run": [], "assumptions": [{
                "key": "outcome_not_recorded", "editable": False,
                "text": "Outcomes are not recorded for judgments in this corpus, so the other side is looked for "
                        "by the words of a different conclusion: " + ", ".join(words) + "."}],
            "strategy": "Research strategy: the same point with the words of a different conclusion"}
    ranked, incomplete = research_search._rank(plan, on_phase)
    # Judgments already read as treating one of this question's saved authorities negatively.
    saved = [r["case_uid"] for r in fetch_all(
        "SELECT DISTINCT case_uid FROM matter_research_items WHERE matter_id = %s AND kind = 'authority' "
        "AND state = 'saved' AND case_uid IS NOT NULL AND (%s::bigint IS NULL OR question_id = %s)",
        [matter.id, question_id, question_id])]
    negative = fetch_all(
        "SELECT cited_case_uid, citing_case_uid, relation, strength, passage, paragraph_number FROM "
        "authority_treatments WHERE cited_case_uid = ANY(%s) AND relation = ANY(%s) ORDER BY checked_at DESC LIMIT 40",
        [saved, list(treatment.GROUPS["negative"])]) if saved else []
    unchecked = [u for u in saved if u not in {r["cited_case_uid"] for r in fetch_all(
        "SELECT DISTINCT cited_case_uid FROM authority_treatment_checks WHERE cited_case_uid = ANY(%s)", [saved])}] \
        if saved else []
    by_word = {r["query"]: r["opposite_word"] for r in plan["routes"]}
    for entry in ranked:
        entry["found_by"] = [{**f, "opposite_word": by_word.get(f.get("query"))} for f in entry["found_by"]]
    block = coverage.build(["supreme_court_judgments"] + (["citation_treatment"] if saved else []),
                           incomplete=incomplete)
    made = _keep_run(matter, p, "contrary", text, plan, ranked, incomplete, block, question_id,
                     {"frame_acts": frame.get("acts") or []})
    cards = research_search.cards(matter, p, ranked[:max(1, min(int(limit), 50))], frame)
    for card, entry in zip(cards, ranked):
        found = [f["opposite_word"] for f in entry["found_by"] if f.get("opposite_word")]
        card["why"] = [{"kind": "different_conclusion_words",
                        "text": "Its text has your point together with the words “" + "”, “".join(found[:3])
                                + "”. Whether it reaches a different conclusion must be read."}] + [
            w for w in card["why"] if w["kind"] in ("same_act", "relied_upon", "recent", "authority_level")]
        card["category"] = "research_lead"
    names = research_search.case_meta(sorted({r["citing_case_uid"] for r in negative}
                                             | {r["cited_case_uid"] for r in negative}))
    return to_jsonable({
        "run_uid": made["run_uid"], "query": text, "question_uid": question_uid, "plan": plan,
        "results": cards, "total": len(ranked), "has_more": len(ranked) > len(cards),
        # What later judgments were already read as saying about the authorities this matter saved.
        "negative_treatment": [{
            "of": {"case_uid": r["cited_case_uid"], "title": names.get(r["cited_case_uid"], {}).get("title")},
            "by": {"case_uid": r["citing_case_uid"], "title": names.get(r["citing_case_uid"], {}).get("title"),
                   "year": names.get(r["citing_case_uid"], {}).get("year")},
            "relation": r["relation"], "label": treatment.LABELS[r["relation"]], "strength": r["strength"],
            "paragraph_number": r["paragraph_number"], "passage": r["passage"], "category": "source_extraction",
        } for r in negative],
        "treatment_not_checked": len(unchecked),
        "note": CONTRARY_NOTE, "coverage": block, "incomplete": incomplete,
        "warnings": ([f"The treatment of {len(unchecked)} saved "
                      f"{'authority has' if len(unchecked) == 1 else 'authorities have'} not been checked, so "
                      "negative treatment of them would not appear here."] if unchecked else []),
    })


# ---------------------------------------------------------------------------
# Similar cases
# ---------------------------------------------------------------------------

#: The recorded details that describe what kind of case this is. No party.
SIMILARITY_FIELDS: tuple[str, ...] = (*framing.FRAME_FIELDS, "allegations", "incident_place")
_PARTY_FIELDS = ("petitioner", "respondent", "accused", "complainant", "client", "opposing_party",
                 "opposing_counsel", "assigned_lawyer", "judges")


def _description(matter_uid: str, p: Principal) -> tuple[str, list[dict[str, Any]], dict[str, Any]]:
    """What the matter records about the kind of case it is, as one text, with
    the names of its people taken out. Used only to compare by meaning on this
    machine: it goes into no prompt and to no provider."""
    frame = framing.frame(matter_uid, who=p)
    try:
        scope = cs_scope.open_scope(matter_uid, "research_frame", who=p)
    except guard.AccessDenied:
        return "", [], frame
    if not guard.check("section.view", res.section(scope.matter, facts.SECTION), who=p).allowed:
        return "", [], frame
    known, _conflicting = facts.for_task(scope)
    names = [f["value"] for f in known if f["field_key"] in _PARTY_FIELDS]
    names += [r["name"] for r in fetch_all("SELECT name FROM matter_entities WHERE matter_id = %s "
                                           "AND standing = 'current'", [scope.matter_id])]
    used = [f for f in known if f["field_key"] in SIMILARITY_FIELDS]
    text = ". ".join(f"{f['name']}: {f['value']}" for f in used)
    for name in sorted({n for n in names if len(str(n)) >= 3}, key=len, reverse=True):
        text = re.sub(re.escape(str(name)), "a person", text, flags=re.IGNORECASE)
    return text, [{"key": f["field_key"], "label": f["name"], "status_label": f["status"]} for f in used], frame


def similar(matter_uid: str, *, question_uid: str | None = None, extra: str | None = None, limit: int = 15,
            who: Principal | None = None) -> dict[str, Any]:
    matter, p = access.writer(matter_uid, who)
    question_id = research_search._question_id(matter, question_uid)
    described, used, frame = _description(matter_uid, p)
    text = " ".join(x for x in (described, " ".join(str(extra or "").split())[:500]) if x)
    if len(planning.key_terms(text)) < 3:
        return to_jsonable({
            "run_uid": None, "results": [], "total": 0, "used": used, "note": SIMILARITY_NOTE,
            "reason": "This matter does not record enough about the case yet to look for similar ones. Record its "
                      "provisions, stage and what is alleged, or describe the facts to compare.",
            "coverage": coverage.build([])})
    plan = {"version": planning.PLAN_VERSION, "question": "Cases similar to this matter", "dimensions": {},
            "filters": {}, "routes": [{"route": "meaning", "label": planning.ROUTES["meaning"], "query": text}],
            "not_run": [], "assumptions": [{
                "key": "what_was_compared", "editable": True,
                "text": "Compared by meaning with what this matter records: "
                        + ", ".join(dict.fromkeys(u["label"] for u in used)) + ". Names were left out."}],
            "strategy": "Research strategy: passages close in meaning to what this matter records"}
    ranked, incomplete = research_search._rank(plan)
    # The description is the matter's own. What is kept is that a comparison
    # was made and what it found, not the text it was made from.
    kept_plan = {**plan, "routes": [{**plan["routes"][0], "query": "(this matter's recorded details)"}]}
    block = coverage.build(["supreme_court_judgments"], incomplete=incomplete)
    made = _keep_run(matter, p, "similar", "Cases similar to this matter", kept_plan, ranked, incomplete, block,
                     question_id, {"frame_acts": frame.get("acts") or []})
    cards = research_search.cards(matter, p, ranked[:max(1, min(int(limit), 50))], frame)
    court = frame.get("court")
    for card in cards:
        shared = [r["name"] for r in card["references"] if r["name"] in (frame.get("acts") or [])]
        only_theirs = [r["name"] for r in card["references"] if r["type"] == "act" and r["name"] not in shared][:3]
        card["why_similar"] = [{"text": "A passage in it is close in meaning to what this matter records. "
                                        "Read the passage: closeness in wording is not sameness of facts."}]
        if shared:
            card["why_similar"].append({"text": f"It refers to the {', '.join(shared[:2])}, as this matter does."})
        card["why_different"] = []
        if court and str(card.get("court") or "").casefold() not in str(court).casefold():
            card["why_different"].append({"text": f"It is a decision of the {card.get('court')}; this matter is "
                                                  f"before {court}."})
        if only_theirs:
            card["why_different"].append({"text": "It also refers to " + ", ".join(only_theirs)
                                                  + ", which this matter does not record."})
        if card.get("year"):
            card["why_different"].append({"text": f"It was decided in {card['year']}; the law and the procedure "
                                                  "may have changed since."})
        card["why_different"].append({"text": "Its stage, the relief sought and its outcome are not recorded in "
                                              "this corpus. Read them from the judgment before comparing."})
        card["category"] = "research_lead"
    return to_jsonable({"run_uid": made["run_uid"], "question_uid": question_uid, "results": cards,
                        "total": len(ranked), "has_more": len(ranked) > len(cards), "used": used,
                        "note": SIMILARITY_NOTE, "coverage": block, "incomplete": incomplete, "plan": kept_plan})
