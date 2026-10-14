"""What Study Mode looks things up in, beyond the passages for an explanation.

    results(...)   judgments for "which cases…", from the existing searches
    status(...)    what is known about how later judgments treat one judgment
    coverage(...)  what an answer consulted and what it did not, and why

Explanations draw their passages through `study/service._retrieve`, which has
not changed. This module is the other routes an answer can take: a result set
that is search results and nothing else, and the record of later treatment.
Each calls a service that already exists (`search/`, `boolean/`) as a library;
none of them is altered.

Nothing here writes, and nothing here reads anything that belongs to a tenant.
"""
from __future__ import annotations

import time
from datetime import date, datetime, timezone
from typing import Any, Callable

from Backend.db import fetch_all, fetch_one, table_exists, view_exists

#: A search result's own match type, said in words. Each is a fact about the
#: judgment; none is a judgment about its weight.
_WHY = {
    "citation": "It is the judgment with the citation you gave.",
    "case_alias": "It is known by the name you gave.",
    "resolved_title_alias": "It is known by the name you gave.",
    "query_mapping": "It is the judgment this name refers to.",
    "exact_title": "Its name matches what you typed.",
    "fuzzy_title": "Its name is close to what you typed. Check that it is the one you mean.",
    "party": "A party's name matches what you typed.",
    "exact_phrase": "It contains the exact phrase you typed.",
    "proximity": "It has your words close together.",
    "paragraph_fts": "A paragraph in it contains your words.",
    "metadata": "Its recorded details match your words.",
    "boolean": "It satisfies the query as you wrote it.",
}
_NEGATIVE = ("distinguished", "doubted", "questioned", "criticised", "overruled", "reversed")
_TREATMENT_LABELS = {"followed": "Followed", "applied": "Applied", "relied_on": "Relied on", "approved": "Approved",
                     "explained": "Explained", "distinguished": "Distinguished", "doubted": "Doubted",
                     "questioned": "Questioned", "criticised": "Criticised", "overruled": "Overruled",
                     "reversed": "Reversed", "referred": "Referred to"}

_bounds: dict[str, Any] = {"at": 0.0, "value": None}


def corpus() -> dict[str, Any]:
    """The bounds of Madhav's database, read from it. Cached for ten minutes."""
    now = time.monotonic()
    if _bounds["value"] is not None and now - _bounds["at"] < 600:
        return _bounds["value"]
    row = fetch_one("SELECT count(*) AS n, min(judgment_year) AS year_from, max(judgment_year) AS year_to, "
                    "max(judgment_date) AS latest FROM legal_cases") or {}
    courts = fetch_all("SELECT court_name, count(*) AS n FROM legal_cases WHERE court_name IS NOT NULL "
                       "GROUP BY 1 ORDER BY n DESC LIMIT 6")
    value = {"judgments": int(row.get("n") or 0), "year_from": row.get("year_from"), "year_to": row.get("year_to"),
             "latest_judgment": row["latest"].isoformat() if row.get("latest") else None,
             "courts": [c["court_name"] for c in courts]}
    _bounds.update(at=now, value=value)
    return value


#: Sources this deployment does not hold or does not consult, and why. Named in
#: every answer so that silence is never read as "it was checked".
NOT_CONSULTED: dict[str, tuple[str, str]] = {
    "statute_text": ("The text of statutes and rules",
                     "Madhav's database holds judgments, not the text of statutes. A provision's wording has to be "
                     "read from an official source."),
    "other_courts": ("High Court and tribunal decisions", "Only Supreme Court judgments are held on this deployment."),
    "official_source": ("Official and primary web sources", "Study Mode is not connected to any official source here."),
    "web": ("Other web sources", "Study Mode does not search the web on this deployment."),
}


def coverage(*, searched_database: bool, material: bool, general_knowledge: bool,
             year_from: int | None = None, year_to: int | None = None) -> dict[str, Any]:
    """What one answer consulted, and what it did not."""
    bounds = corpus()
    consulted = []
    if searched_database:
        scope = f"{bounds['judgments']:,} judgments of {', '.join(bounds['courts']) or 'the courts held here'}, " \
                f"{bounds['year_from']} to {bounds['year_to']}"
        if year_from or year_to:
            scope += f"; narrowed to {year_from or bounds['year_from']}–{year_to or bounds['year_to']}"
        consulted.append({"source": "madhav_database", "label": "Madhav database", "detail": scope})
    if material:
        consulted.append({"source": "user_material", "label": "Your material",
                          "detail": "What you pasted or attached. It was read, not authenticated."})
    if general_knowledge:
        consulted.append({"source": "general_knowledge", "label": "General model knowledge",
                          "detail": "What the model knows in general. It is not checked against any source and can be wrong."})
    return {
        "as_of": datetime.now(timezone.utc).isoformat(),
        "consulted": consulted,
        "not_consulted": [{"source": key, "label": label, "reason": reason} for key, (label, reason) in NOT_CONSULTED.items()],
        "corpus": bounds,
        "limits": ([f"The database ends at a judgment dated {bounds['latest_judgment']}. Anything decided after that, "
                    "or by another court, is not in it."] if searched_database and bounds.get("latest_judgment") else []),
    }


def case_meta(case_uids: list[str]) -> dict[str, dict[str, Any]]:
    """Each judgment as the corpus records it, with reviewed corrections applied."""
    if not case_uids:
        return {}
    if view_exists("v_resolved_cases"):
        rows = fetch_all(
            "SELECT c.case_uid, COALESCE(v.resolved_case_title, c.case_title) AS case_title, c.petitioner, c.respondent, "
            "COALESCE(v.resolved_court_name, c.court_name) AS court_name, "
            "COALESCE(v.resolved_judgment_date, c.judgment_date) AS judgment_date, "
            "COALESCE(v.resolved_judgment_year, c.judgment_year) AS judgment_year, "
            "COALESCE(v.resolved_primary_citation, c.primary_citation) AS primary_citation, c.neutral_citation, "
            "c.case_number FROM legal_cases c LEFT JOIN v_resolved_cases v ON v.id = c.id WHERE c.case_uid = ANY(%s)",
            [case_uids])
    else:
        rows = fetch_all("SELECT case_uid, case_title, petitioner, respondent, court_name, judgment_date, judgment_year, "
                         "primary_citation, neutral_citation, case_number FROM legal_cases WHERE case_uid = ANY(%s)",
                         [case_uids])
    out = {}
    for r in rows:
        title = r.get("case_title") or " v. ".join(x for x in (r.get("petitioner"), r.get("respondent")) if x) \
            or r.get("case_number") or r.get("primary_citation") or "Judgment"
        out[str(r["case_uid"])] = {
            "case_uid": str(r["case_uid"]), "title": " ".join(str(title).split()), "court": r.get("court_name"),
            "year": r.get("judgment_year"),
            "date": r["judgment_date"].isoformat() if isinstance(r.get("judgment_date"), date) else None,
            "citation": r.get("primary_citation") or r.get("neutral_citation"),
        }
    return out


def results(subject: str, *, year_from: int | None = None, year_to: int | None = None, limit: int = 8,
            boolean: bool = False, newest_first: bool = False,
            on_phase: Callable[[str], None] | None = None) -> dict[str, Any]:
    """Judgments for a question that asks for judgments.

    Returns evidence (one passage a judgment, labelled E1…) and the same
    judgments as list items. Every item is a row the search returned; nothing
    is added, summarised or ranked by a model.
    """
    from Backend.models import SearchFilters

    filters = SearchFilters(year_from=year_from, year_to=year_to) if (year_from or year_to) else None
    wanted = max(1, min(int(limit), 12))
    how = "research"
    if boolean:
        from Backend.boolean.executor import boolean_search

        try:
            found = boolean_search(subject, filters, limit=wanted * (3 if newest_first else 1), on_phase=on_phase)
            how = "boolean"
        except Exception as exc:  # noqa: BLE001 - a query that is not valid boolean is searched as words instead
            if type(exc).__name__ == "JobCancelled" or getattr(exc, "code", None) in ("cancelled", "timeout"):
                raise
            found = None
    if not boolean or found is None:
        from Backend.search.research_search_service import search

        found = search(subject, filters, mode="research", limit=wanted * (3 if newest_first else 1), on_phase=on_phase)
        how = "research"
    rows = [r for r in found.get("results") or [] if r.get("case_uid")]
    meta = case_meta([str(r["case_uid"]) for r in rows])
    if newest_first:
        rows.sort(key=lambda r: (-(int(r.get("judgment_year") or 0)),
                                 -(float(r.get("score") or 0))))
    evidence, items = [], []
    for n, r in enumerate(rows[:wanted], 1):
        uid = str(r["case_uid"])
        m = meta.get(uid) or {}
        passage = next(iter(r.get("paragraphs") or []), None) or r
        text = " ".join(str(passage.get("snippet") or "").split())
        match = r.get("match_type") or next(iter(r.get("match_types") or []), None)
        label = f"E{n}"
        evidence.append({
            "evidence_id": label, "case_uid": uid, "case_title": m.get("title") or r.get("case_title"),
            "court_name": m.get("court") or r.get("court_name"), "judgment_year": m.get("year") or r.get("judgment_year"),
            "citation": m.get("citation") or r.get("primary_citation"), "paragraph_id": passage.get("paragraph_id"),
            "paragraph_number": passage.get("paragraph_number"), "page_number": passage.get("page_number"),
            "text": text, "source_class": "madhav_database",
        })
        items.append({
            "label": label, "case_uid": uid, "title": m.get("title") or r.get("case_title") or "Judgment",
            "court": m.get("court") or r.get("court_name"), "year": m.get("year") or r.get("judgment_year"),
            "date": m.get("date"), "citation": m.get("citation") or r.get("primary_citation"),
            "passage": text, "paragraph_number": passage.get("paragraph_number"), "page_number": passage.get("page_number"),
            # Why it is in the list: how the search found it. Not how much it matters.
            "why": _WHY.get("boolean" if how == "boolean" else str(match), "The search matched it to your words."),
            "sources": [label], "provenance": "madhav_database",
        })
    return {"evidence": evidence, "items": items, "total": found.get("total_cases") or found.get("total_returned") or len(rows),
            "total_is_floor": bool(found.get("total_is_floor")), "method": how}


def status(case_uid: str) -> dict[str, Any]:
    """What is on record about how later judgments treat one judgment.

    Read only. Findings are those already derived from citing paragraphs (in a
    matter's research); nothing new is read here, so "none recorded" means
    exactly that and is said so. It never says a judgment is or is not good law.
    """
    cited = fetch_one("SELECT count(DISTINCT source_case_uid) AS n FROM case_relationships WHERE target_case_uid = %s "
                      "AND resolution_status IN ('resolved', 'resolved_fuzzy')", [case_uid]) or {}
    findings: list[dict[str, Any]] = []
    read = 0
    last = None
    if table_exists("authority_treatments") and table_exists("authority_treatment_checks"):
        checks = fetch_one("SELECT count(DISTINCT citing_case_uid) AS n, max(checked_at) AS at "
                           "FROM authority_treatment_checks WHERE cited_case_uid = %s", [case_uid]) or {}
        read, last = int(checks.get("n") or 0), checks.get("at")
        rows = fetch_all("SELECT citing_case_uid, relation, strength, passage, paragraph_number FROM authority_treatments "
                         "WHERE cited_case_uid = %s ORDER BY (relation = ANY(%s)) DESC, checked_at DESC LIMIT 12",
                         [case_uid, list(_NEGATIVE)])
        names = case_meta([str(r["citing_case_uid"]) for r in rows])
        for r in rows:
            by = names.get(str(r["citing_case_uid"])) or {}
            findings.append({"relation": r["relation"], "label": _TREATMENT_LABELS.get(r["relation"], r["relation"]),
                             "negative": r["relation"] in _NEGATIVE, "strength": r["strength"],
                             "case_uid": str(r["citing_case_uid"]), "title": by.get("title") or "A later judgment",
                             "year": by.get("year"), "citation": by.get("citation"),
                             "paragraph_number": r.get("paragraph_number"), "passage": " ".join(str(r["passage"]).split())})
    return {"cited_by": int(cited.get("n") or 0), "read": read,
            "last_checked": last.isoformat() if isinstance(last, datetime) else None, "findings": findings}
