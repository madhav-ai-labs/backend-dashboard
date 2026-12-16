"""A search of the judgment corpus, asked from inside a matter.

    run(matter_uid, query, ...)        plan it, search each route, explain each result, keep the run
    page(matter_uid, run_uid, ...)     another page of the same ranked list, without searching again
    runs(matter_uid, ...)              the searches this matter has made

The searching is the existing corpus search, called exactly as anything else
calls it (`search.research_search_service.search`, `search.semantic_retrieval`),
once for each route of the plan. What this adds is around it:

* the plan (`planning.py`), built from the question and the matter's frame;
* one ranked list from every route, in which a judgment found several ways is
  one result that says every way it was found;
* **why each result is there**, in sentences made from what is actually known:
  how it matched, which Acts it refers to that the matter also involves, how
  often later judgments in the corpus cite it, how recent it is;
* what this corpus cannot say about a judgment (`unavailable`): its outcome
  and its procedural posture are not recorded here, so a card does not show one;
* whether this matter has already saved or set the judgment aside;
* the coverage block; and
* the run itself, kept with its plan, its ranking version and the ids it
  retrieved, so the same list can be paged, revisited and accounted for.

Nothing of the matter goes into a search except the provisions of its frame
(when the question names none), which are public law, not client detail. No
model is involved.
"""
from __future__ import annotations

from datetime import date
from typing import Any

from Backend.authz.principal import Principal
from Backend.authz.resources import Resource
from Backend.casespace.facts import ContextError
from Backend.casespace.fields import FieldError
from Backend.casespace.research import access, coverage, framing, planning
from Backend.db import as_jsonb, db_cursor, fetch_all, fetch_one, to_jsonable

RANKING_VERSION = "matter-research-rank-1"
#: How much a route's finding counts. An identity match (the very judgment
#: asked for) outranks a resemblance.
ROUTE_WEIGHT = {"citation": 1.0, "case_name": 1.0, "exact_phrase": 0.95, "keyword": 0.9, "provision": 0.8,
                "formulation": 0.75, "meaning": 0.7}
PER_ROUTE = 40
KEPT = 200
_RESOLVED = ("resolved", "resolved_fuzzy")
RECENT_YEARS = 3
WIDELY_CITED = 10


# ---------------------------------------------------------------------------
# What is known about a judgment
# ---------------------------------------------------------------------------

_view_present: list[bool] = []


def _resolved_view() -> bool:
    if not _view_present:
        from Backend.db import view_exists

        _view_present.append(view_exists("v_resolved_cases"))
    return _view_present[0]


def case_meta(case_uids: list[str]) -> dict[str, dict[str, Any]]:
    """Identity of each judgment, as the corpus records it."""
    if not case_uids:
        return {}
    # Reviewed corrections to a judgment's name, court, date and citation live
    # in `v_resolved_cases`, which overlays them on the corpus without writing
    # to it. Where the view is present it is what is shown.
    if _resolved_view():
        rows = fetch_all(
            "SELECT c.case_uid, COALESCE(v.resolved_case_title, c.case_title) AS case_title, "
            "COALESCE(v.resolved_petitioner, c.petitioner) AS petitioner, "
            "COALESCE(v.resolved_respondent, c.respondent) AS respondent, "
            "COALESCE(v.resolved_court_name, c.court_name) AS court_name, c.court_level, "
            "COALESCE(v.resolved_judgment_date, c.judgment_date) AS judgment_date, "
            "COALESCE(v.resolved_judgment_year, c.judgment_year) AS judgment_year, "
            "COALESCE(v.resolved_primary_citation, c.primary_citation) AS primary_citation, "
            "COALESCE(v.resolved_neutral_citation, c.neutral_citation) AS neutral_citation, "
            "COALESCE(v.resolved_case_number, c.case_number) AS case_number "
            "FROM legal_cases c LEFT JOIN v_resolved_cases v ON v.id = c.id WHERE c.case_uid = ANY(%s)", [case_uids])
    else:
        rows = fetch_all(
            "SELECT case_uid, case_title, petitioner, respondent, court_name, court_level, judgment_date, "
            "judgment_year, primary_citation, neutral_citation, case_number FROM legal_cases "
            "WHERE case_uid = ANY(%s)", [case_uids])
    out = {}
    for r in rows:
        title = r.get("case_title") or " v. ".join(x for x in (r.get("petitioner"), r.get("respondent")) if x) \
            or r.get("case_number") or r.get("primary_citation") or "Judgment"
        out[r["case_uid"]] = {
            "case_uid": r["case_uid"], "title": title, "court": r.get("court_name"),
            "authority_level": r.get("court_level"), "decision_date": r.get("judgment_date"),
            "year": r.get("judgment_year"), "citation": r.get("primary_citation") or r.get("neutral_citation"),
            "case_number": r.get("case_number"),
        }
    return out


def cited_by(case_uids: list[str]) -> dict[str, int]:
    """How many judgments in this corpus cite each one."""
    if not case_uids:
        return {}
    rows = fetch_all("SELECT target_case_uid AS uid, count(DISTINCT source_case_uid) AS n FROM case_relationships "
                     "WHERE target_case_uid = ANY(%s) AND resolution_status = ANY(%s) GROUP BY 1",
                     [case_uids, list(_RESOLVED)])
    return {r["uid"]: int(r["n"]) for r in rows}


def references(case_uids: list[str]) -> dict[str, list[dict[str, str]]]:
    """The Acts and Articles each judgment is recorded as referring to. This
    corpus records references at that level, not section by section."""
    if not case_uids:
        return {}
    rows = fetch_all(
        "SELECT c.case_uid, r.ref_type, r.ref_name, count(*) AS n FROM case_legal_reference_links l "
        "JOIN legal_references r ON r.id = l.ref_id JOIN legal_cases c ON c.id = l.case_id "
        "WHERE c.case_uid = ANY(%s) AND r.ref_type IN ('act', 'article') GROUP BY 1, 2, 3 ORDER BY n DESC",
        [case_uids])
    out: dict[str, list[dict[str, str]]] = {}
    for r in rows:
        name = " ".join(str(r["ref_name"]).split())
        label = f"Article {name}" if r["ref_type"] == "article" else name
        bucket = out.setdefault(r["case_uid"], [])
        if len(bucket) < 8 and not any(b["name"] == label for b in bucket):
            bucket.append({"type": r["ref_type"], "name": label})
    return out


def saved_state(matter: Resource, who: Principal, case_uids: list[str]) -> dict[str, dict[str, Any]]:
    """Whether this matter has already saved or set aside each judgment."""
    if not case_uids:
        return {}
    rows = fetch_all(
        "SELECT item_uid::text AS item_uid, case_uid, state, stance FROM matter_research_items WHERE matter_id = %s "
        "AND kind = 'authority' AND case_uid = ANY(%s) AND state <> 'archived' "
        "AND (visibility = 'matter' OR created_by_user_id = %s) ORDER BY id", [matter.id, case_uids, who.user_id])
    return {r["case_uid"]: {"item_uid": r["item_uid"], "state": r["state"], "stance": r["stance"]} for r in rows}


def treatment_summary(case_uids: list[str]) -> dict[str, dict[str, Any]]:
    """What has been read so far about how later judgments treat each one."""
    if not case_uids:
        return {}
    checks = fetch_all("SELECT cited_case_uid AS uid, count(*) AS n, max(checked_at) AS at "
                       "FROM authority_treatment_checks WHERE cited_case_uid = ANY(%s) GROUP BY 1", [case_uids])
    found = fetch_all("SELECT cited_case_uid AS uid, relation, count(DISTINCT citing_case_uid) AS n "
                      "FROM authority_treatments WHERE cited_case_uid = ANY(%s) GROUP BY 1, 2", [case_uids])
    out = {c["uid"]: {"status": "checked", "citing_read": int(c["n"]), "last_checked": c["at"], "relations": {}}
           for c in checks}
    for f in found:
        out.setdefault(f["uid"], {"status": "checked", "citing_read": 0, "last_checked": None, "relations": {}})
        out[f["uid"]]["relations"][f["relation"]] = int(f["n"])
    return out


# ---------------------------------------------------------------------------
# Searching each route
# ---------------------------------------------------------------------------

def _filters(plan: dict[str, Any]):
    from Backend.models import SearchFilters

    # Year only. The corpus's Act, section, judge and subject columns are empty,
    # so a filter on any of them would silently return nothing.
    return SearchFilters(**plan["filters"]) if plan.get("filters") else None


def _route_rows(route: dict[str, Any], plan: dict[str, Any], on_phase=None) -> list[dict[str, Any]]:
    """One route's results: judgments, best first, each with its passages."""
    if route["route"] == "meaning":
        from Backend.search.semantic_retrieval import search_semantic_chunks

        by_case: dict[str, dict[str, Any]] = {}
        years = plan.get("filters") or {}
        for hit in search_semantic_chunks(route["query"], limit=PER_ROUTE * 2):
            uid = hit.get("case_uid")
            if not uid:
                continue
            entry = by_case.setdefault(uid, {"case_uid": uid, "score": float(hit.get("similarity") or 0),
                                             "match_types": ["semantic"], "paragraphs": []})
            if len(entry["paragraphs"]) < 2:
                numbers = hit.get("paragraph_numbers") or []
                entry["paragraphs"].append({"paragraph_number": numbers[0] if numbers else None,
                                            "page_number": hit.get("page_start"),
                                            "snippet": " ".join(str(hit.get("text") or "").split())[:420],
                                            "score": float(hit.get("similarity") or 0)})
        rows = list(by_case.values())
        if years:
            meta = case_meta([r["case_uid"] for r in rows])
            rows = [r for r in rows if (meta.get(r["case_uid"], {}).get("year") or 0) >= years.get("year_from", 0)
                    and (meta.get(r["case_uid"], {}).get("year") or 0) <= years.get("year_to", 9999)]
        return rows[:PER_ROUTE]
    from Backend.search.research_search_service import search as corpus_search

    found = corpus_search(route["query"], _filters(plan), mode="research", limit=PER_ROUTE, on_phase=on_phase)
    rows = []
    for r in found.get("results") or []:
        passages = r.get("paragraphs") or ([{"paragraph_number": r.get("paragraph_number"),
                                             "page_number": r.get("page_number"), "snippet": r.get("snippet"),
                                             "score": r.get("score")}] if r.get("snippet") else [])
        rows.append({"case_uid": r.get("case_uid"), "score": float(r.get("score") or 0),
                     "match_types": list(r.get("match_types") or [r.get("match_type")]),
                     "paragraphs": [{"paragraph_number": p.get("paragraph_number"),
                                     "page_number": p.get("page_number"),
                                     "snippet": " ".join(str(p.get("snippet") or "").split())[:420],
                                     "score": p.get("score")} for p in passages[:3] if p.get("snippet")]})
    return [r for r in rows if r["case_uid"]]


def _rank(plan: dict[str, Any], on_phase=None) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Every route's results as one list, and which routes did not finish."""
    import time

    by_case: dict[str, dict[str, Any]] = {}
    incomplete: list[dict[str, Any]] = []
    for route in plan["routes"]:
        started = time.monotonic()
        try:
            rows = _route_rows(route, plan, on_phase)
            # Where the time went, and how much each way of looking found:
            # kept on the plan, so a slow or empty route can be seen.
            route["found"], route["ms"] = len(rows), round((time.monotonic() - started) * 1000)
        except Exception as exc:  # noqa: BLE001 - one route failing must not lose the others
            if type(exc).__name__ in ("JobCancelled",) or getattr(exc, "code", None) in ("cancelled", "timeout"):
                raise
            incomplete.append({"part": route["route"], "label": route["label"], "query": route["query"],
                               "reason": "This part of the search could not be completed."})
            continue
        weight = ROUTE_WEIGHT.get(route["route"], 0.7)
        for rank, row in enumerate(rows):
            score = weight * (1 - rank / max(len(rows), PER_ROUTE))
            entry = by_case.setdefault(row["case_uid"], {"case_uid": row["case_uid"], "score": 0.0, "routes": [],
                                                         "match_types": [], "passages": [], "found_by": []})
            entry["score"] = max(entry["score"], score)
            if route["route"] not in entry["routes"]:
                entry["routes"].append(route["route"])
                entry["found_by"].append({k: route[k] for k in ("route", "query", "provision", "with", "generated")
                                          if k in route})
            entry["match_types"] = sorted(set(entry["match_types"]) | {t for t in row["match_types"] if t})
            seen = {(p.get("paragraph_number"), p.get("snippet")) for p in entry["passages"]}
            for p in row["paragraphs"]:
                if (p.get("paragraph_number"), p.get("snippet")) not in seen and len(entry["passages"]) < 3:
                    entry["passages"].append(p)
    for entry in by_case.values():
        # Found several independent ways is a reason to look at it sooner.
        entry["score"] = round(min(1.0, entry["score"] + 0.04 * (len(entry["routes"]) - 1)), 4)
    ranked = sorted(by_case.values(), key=lambda e: (-e["score"], e["case_uid"]))
    return ranked[:KEPT], incomplete


# ---------------------------------------------------------------------------
# A result card
# ---------------------------------------------------------------------------

_HOW = {
    "keyword": "Its text contains the words of your question.",
    "exact_phrase": "It contains the exact phrase you quoted.",
    "citation": "It is the judgment with the citation you gave.",
    "case_name": "Its name matches the judgment you named.",
    "meaning": "A passage in it is close in meaning to your question. It may not use your words.",
}


def why(entry: dict[str, Any], meta: dict[str, Any], refs: list[dict[str, str]], cited: int,
        frame: dict[str, Any] | None) -> list[dict[str, str]]:
    """Why this judgment is in the list. Each reason is a fact about it."""
    reasons: list[dict[str, str]] = []
    for found in entry["found_by"]:
        route = found["route"]
        if route == "provision":
            reasons.append({"kind": "same_provision",
                            "text": f"Its text discusses {found.get('provision') or 'the provision'}."})
        elif route == "formulation":
            reasons.append({"kind": "formulation",
                            "text": f"Found by another way the point is written: “{found.get('with')}”. "
                                    "Check that it is the same point."})
        elif route in _HOW:
            reasons.append({"kind": route, "text": _HOW[route]})
    shared = [r["name"] for r in refs if frame and r["name"] in (frame.get("acts") or [])]
    if shared:
        reasons.append({"kind": "same_act",
                        "text": f"It refers to the {', '.join(shared[:2])}, which this matter also involves."})
    if cited >= WIDELY_CITED:
        reasons.append({"kind": "relied_upon",
                        "text": f"{cited} later judgments in this corpus cite it."})
    year = meta.get("year")
    if year and year >= date.today().year - RECENT_YEARS:
        reasons.append({"kind": "recent", "text": f"It was decided in {year}."})
    if meta.get("authority_level") == "supreme_court":
        reasons.append({"kind": "authority_level", "text": "It is a decision of the Supreme Court of India."})
    return reasons


def cards(matter: Resource, who: Principal, entries: list[dict[str, Any]], frame: dict[str, Any] | None,
          *, start: int = 0) -> list[dict[str, Any]]:
    uids = [e["case_uid"] for e in entries]
    meta, cited, refs = case_meta(uids), cited_by(uids), references(uids)
    saved, treated = saved_state(matter, who, uids), treatment_summary(uids)
    out = []
    for n, entry in enumerate(entries):
        m = meta.get(entry["case_uid"])
        if m is None:
            continue                                 # no longer in the corpus
        own_refs = refs.get(entry["case_uid"], [])
        out.append({
            **m, "rank": start + n + 1, "relevance": entry["score"],
            "source_class": "primary", "source": "supreme_court_judgments",
            "references": own_refs, "cited_by": cited.get(entry["case_uid"], 0),
            "why": why(entry, m, own_refs, cited.get(entry["case_uid"], 0), frame),
            "routes": entry["routes"], "passages": entry["passages"],
            "treatment": treated.get(entry["case_uid"]) or {"status": "not_checked"},
            "saved": saved.get(entry["case_uid"]),
            # Said, rather than left blank: this corpus does not record these.
            "unavailable": ["outcome", "procedural_posture", "bench"],
            "source_available": True,
        })
    return out


# ---------------------------------------------------------------------------
# A run
# ---------------------------------------------------------------------------

def _question_id(matter: Resource, question_uid: str | None) -> int | None:
    if not question_uid:
        return None
    row = fetch_one("SELECT id FROM matter_research_questions WHERE question_uid::text = %s AND matter_id = %s",
                    [str(question_uid), matter.id])
    if row is None:
        raise ContextError("not_found", "That research question is not in this matter.", status=404)
    return int(row["id"])


def run(matter_uid: str, query: str, *, question_uid: str | None = None, options: dict[str, Any] | None = None,
        limit: int = 20, on_phase=None, job_uid: str | None = None, who: Principal | None = None) -> dict[str, Any]:
    """Plan and run one search for a matter, and keep it."""
    matter, p = access.writer(matter_uid, who)
    text = " ".join(str(query or "").split())
    if len(text) < 3:
        raise FieldError("Ask a question or name what you are looking for.")
    if len(text) > 1000:
        raise FieldError("A research question is at most 1,000 characters.")
    question_id = _question_id(matter, question_uid)
    options = dict(options or {})
    frame = framing.frame(matter_uid, who=p) if options.get("use_matter_context", True) else None
    plan = planning.plan(text, frame=frame, options=options)
    ranked, incomplete = _rank(plan, on_phase)
    searched = ["supreme_court_judgments"]
    block = coverage.build(searched, incomplete=incomplete,
                           not_searched={n["source"]: n["reason"] for n in plan["not_run"]})
    status = "partial" if incomplete else "complete"
    with db_cursor(commit=True) as cur:
        cur.execute(
            "INSERT INTO matter_research_runs (organization_id, matter_id, question_id, kind, query, plan, scope, "
            "coverage, ranking_version, result_ids, result, incomplete, status, job_uid, created_by_user_id, "
            "finished_at) VALUES (%s, %s, %s, 'search', %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, NOW()) "
            "RETURNING id, run_uid::text AS run_uid, created_at",
            [matter.org_id, matter.id, question_id, text, as_jsonb(plan),
             as_jsonb({"filters": plan["filters"], "options": options, "matter_context": bool(frame)}),
             as_jsonb(block), RANKING_VERSION, as_jsonb([e["case_uid"] for e in ranked]),
             as_jsonb({"ranked": ranked, "frame_acts": (frame or {}).get("acts") or []}), as_jsonb(incomplete),
             status, job_uid, p.user_id])
        made = dict(cur.fetchone())
        access.record(cur, matter, p, "searched", question_id=question_id, run_id=made["id"],
                      detail={"results": len(ranked), "routes": [r["route"] for r in plan["routes"]],
                              "incomplete": len(incomplete)})
        if question_id is not None:
            cur.execute("UPDATE matter_research_questions SET last_researched_at = NOW(), status = CASE WHEN status "
                        "= 'open' THEN 'researching' ELSE status END, updated_at = NOW() WHERE id = %s",
                        [question_id])
    limit = max(1, min(int(limit), 50))
    return to_jsonable({
        "run_uid": made["run_uid"], "query": text, "question_uid": question_uid, "status": status,
        "plan": plan, "results": cards(matter, p, ranked[:limit], frame), "total": len(ranked),
        "total_is_floor": len(ranked) >= KEPT, "has_more": len(ranked) > limit,
        "next_offset": limit if len(ranked) > limit else None,
        "coverage": block, "incomplete": incomplete, "ranking_version": RANKING_VERSION,
        "warnings": _warnings(ranked, plan, incomplete), "searched_at": made["created_at"],
    })


def _warnings(ranked: list[dict[str, Any]], plan: dict[str, Any], incomplete: list[dict[str, Any]]) -> list[str]:
    out = []
    if not ranked:
        out.append("Nothing was found in the Supreme Court judgments held here. That is not a finding that no "
                   "authority exists: see what was not searched.")
    if incomplete:
        out.append("Part of this search could not be completed. The results are from the parts that were.")
    if any(r.get("generated") for r in plan["routes"]):
        out.append("Some results were found by other ways of writing the point, which Madhav generated. "
                   "They are marked; check that each is about the same point.")
    return out


def _run_row(matter: Resource, run_uid: str) -> dict[str, Any]:
    row = fetch_one(
        "SELECT r.id, r.run_uid::text AS run_uid, r.kind, r.query, r.plan, r.scope, r.coverage, r.ranking_version, "
        "r.model_name, r.prompt_version, r.result, r.incomplete, r.status, r.created_at, r.finished_at, "
        "q.question_uid::text AS question_uid, u.full_name AS created_by FROM matter_research_runs r "
        "LEFT JOIN matter_research_questions q ON q.id = r.question_id "
        "LEFT JOIN app_users u ON u.id = r.created_by_user_id WHERE r.run_uid::text = %s AND r.matter_id = %s",
        [str(run_uid), matter.id])
    if row is None:
        raise ContextError("not_found", "That research run is not in this matter.", status=404)
    return dict(row)


def page(matter_uid: str, run_uid: str, *, offset: int = 0, limit: int = 20, who: Principal | None = None
         ) -> dict[str, Any]:
    """A saved search, or a further page of it. Nothing is searched again: this
    is the list as it was ranked then, with what is known about each judgment
    now (whether it has since been saved, what treatment has since been read)."""
    matter, p = access.reader(matter_uid, who)
    row = _run_row(matter, run_uid)
    ranked = (row.get("result") or {}).get("ranked") or []
    limit, offset = max(1, min(int(limit), 50)), max(0, int(offset))
    frame = {"acts": (row.get("result") or {}).get("frame_acts") or []}
    return to_jsonable({
        "run_uid": row["run_uid"], "kind": row["kind"], "query": row["query"], "question_uid": row["question_uid"],
        "status": row["status"], "plan": row["plan"],
        # A `similar` or `contrary` run keeps ranked judgments too, in exactly
        # this shape: `discover` builds them with this module's own `_rank()`
        # and calls this module's own `cards()` on them. Answering `[]` for them
        # made the kept run unreadable — the screen could only report that a
        # search had matched nothing, which is not what the run was. Every other
        # kind keeps something that is not a list of judgments (a position, a
        # comparison, a treatment reading); for those `result` is the answer.
        "results": cards(matter, p, ranked[offset:offset + limit], frame, start=offset)
        if row["kind"] in ("search", "similar", "contrary") else [],
        "result": {k: v for k, v in (row.get("result") or {}).items() if k not in ("ranked", "frame_acts")},
        "total": len(ranked), "has_more": offset + limit < len(ranked),
        "next_offset": offset + limit if offset + limit < len(ranked) else None,
        "coverage": row["coverage"], "incomplete": row["incomplete"], "ranking_version": row["ranking_version"],
        "model_name": row.get("model_name"), "prompt_version": row.get("prompt_version"),
        "searched_at": row["created_at"], "created_by": row.get("created_by"),
        # Reproducibility: what would have to be the same to get this list again.
        "reproducible_from": {"query": row["query"], "plan_version": (row["plan"] or {}).get("version"),
                              "ranking_version": row["ranking_version"], "filters": (row["scope"] or {}).get("filters"),
                              "corpus_as_of": (row["coverage"] or {}).get("as_of")},
    })


def runs(matter_uid: str, *, question_uid: str | None = None, kind: str | None = None, limit: int = 30,
         offset: int = 0, who: Principal | None = None) -> dict[str, Any]:
    matter, _p = access.reader(matter_uid, who)
    where, params = "r.matter_id = %s", [matter.id]
    if question_uid:
        where += " AND q.question_uid::text = %s"
        params.append(str(question_uid))
    if kind:
        where += " AND r.kind = %s"
        params.append(kind)
    rows = fetch_all(
        f"SELECT r.run_uid::text AS run_uid, r.kind, r.query, r.status, r.created_at, r.finished_at, "
        f"jsonb_array_length(r.result_ids) AS results, jsonb_array_length(r.incomplete) AS incomplete, "
        f"r.plan ->> 'strategy' AS strategy, q.question_uid::text AS question_uid, u.full_name AS created_by "
        f"FROM matter_research_runs r LEFT JOIN matter_research_questions q ON q.id = r.question_id "
        f"LEFT JOIN app_users u ON u.id = r.created_by_user_id WHERE {where} ORDER BY r.id DESC LIMIT %s OFFSET %s",
        [*params, max(1, min(int(limit), 100)) + 1, max(0, int(offset))])
    limit = max(1, min(int(limit), 100))
    return to_jsonable({"results": rows[:limit], "has_more": len(rows) > limit})
