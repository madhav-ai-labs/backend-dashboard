"""Two lookups that this corpus can only partly answer, and say so.

    provision(matter_uid, name)        the judgments that discuss an Act, an Article or a section
    judicial_context(matter_uid, ...)  what can honestly be said about a judge's decisions here

**Provisions.** This deployment holds judgments, not statutes. It cannot show
a provision's text, its history or its amendments, and a provision page says
that first. What it can show is where the corpus discusses it: for an Act or
an Article of the Constitution, the judgments recorded as referring to it; for
a section, the judgments whose text mentions it, with the passage. The corpus
records references at the level of the Act and the Article, not the section,
so a section page is a text search and is labelled as one.

**Judicial context.** The specification allows statistics about a judge only
"when the dataset and criteria are explicit", and forbids any claim about a
judge's leanings. Here the data does not support even the first: the bench is
recorded for a small fraction of judgments and the names are extraction noise,
and no judgment's outcome is recorded. So this returns no statistics at all.
It returns the judgments whose *text mentions* the name, says that a mention
is not authorship, and gives the numbers that show why nothing more is offered.
"""
from __future__ import annotations

import re
from typing import Any

from Backend.authz.principal import Principal
from Backend.casespace.fields import FieldError
from Backend.casespace.research import access, coverage, framing, planning
from Backend.casespace.research import search as research_search
from Backend.db import fetch_all, fetch_one, to_jsonable

_SECTION = re.compile(r"^\s*(?:section|sec\.?|s\.|u/s)\s*(\d{1,4}[A-Za-z]{0,2}(?:\(\d+\))?)\s*(?:of\s+(?:the\s+)?)?(.*)$",
                      re.IGNORECASE)
_ARTICLE = re.compile(r"^\s*art(?:icle|\.)?\s*(\d{1,3}[A-Za-z]?)\s*$", re.IGNORECASE)


def _reference_rows(ref_type: str, name: str) -> list[dict[str, Any]]:
    if ref_type == "article":
        return fetch_all("SELECT id, ref_name FROM legal_references WHERE ref_type = 'article' "
                         "AND btrim(ref_name) = %s", [name])
    like = "%" + " ".join(name.split()).replace("%", "") + "%"
    return fetch_all("SELECT id, ref_name FROM legal_references WHERE ref_type = 'act' "
                     "AND regexp_replace(ref_name, '\\s+', ' ', 'g') ILIKE %s ORDER BY length(ref_name) LIMIT 12",
                     [like])


def provision(matter_uid: str, name: str, *, limit: int = 15, who: Principal | None = None) -> dict[str, Any]:
    matter, p = access.reader(matter_uid, who)
    text = " ".join(str(name or "").split())
    if len(text) < 2:
        raise FieldError("Name the provision.")
    frame = framing.frame(matter_uid, who=p)
    section, article = _SECTION.match(text), _ARTICLE.match(text)
    unavailable = [{"part": part, "reason": coverage.not_searched_reason(source)} for part, source in (
        ("current_text", "statute_text"), ("historical_text", "statute_text"), ("amendments", "amendment_history"),
        ("commencement", "amendment_history"), ("rules_and_notifications", "notifications"),
        ("high_court_interpretation", "high_court_judgments"))]
    out: dict[str, Any] = {
        "provision": text, "in_this_matter": text.casefold() in {str(x).casefold() for x in frame["provisions"]},
        # Said first, and every time: this page is not the law's text.
        "unavailable": unavailable,
        "note": "This page shows where judgments in this corpus discuss the provision. It is not the text of the "
                "law and says nothing of amendments. Read the provision from an official source.",
    }
    if section:
        act = extraction_act(section.group(2))
        query = f"\"Section {section.group(1)}\"" + (f" {act}" if act else "")
        from Backend.search.research_search_service import search as corpus_search

        found = corpus_search(query, None, mode="research", limit=max(1, min(int(limit), 40)))
        entries = [{"case_uid": r["case_uid"], "score": float(r.get("score") or 0), "routes": ["exact_phrase"],
                    "match_types": list(r.get("match_types") or []), "found_by": [{"route": "exact_phrase",
                                                                                    "query": query}],
                    "passages": [{"paragraph_number": x.get("paragraph_number"), "page_number": x.get("page_number"),
                                  "snippet": " ".join(str(x.get("snippet") or "").split())[:420]}
                                 for x in (r.get("paragraphs") or [])[:2] if x.get("snippet")]}
                   for r in found.get("results") or [] if r.get("case_uid")]
        out.update(level="section", method="text_search",
                   method_note="References are recorded in this corpus by Act and by Article, not by section. "
                               "These are judgments whose text mentions the section; the passage shows how.",
                   judgments={"total": found.get("total_cases"), "total_is_floor": found.get("total_is_floor"),
                              "results": research_search.cards(matter, p, entries, frame)})
        searched = ["supreme_court_judgments"]
    else:
        kind = "article" if article else "act"
        key = article.group(1) if article else text
        refs = _reference_rows(kind, key)
        ids = [r["id"] for r in refs]
        total = fetch_one("SELECT count(DISTINCT case_id) AS n FROM case_legal_reference_links WHERE ref_id = ANY(%s)",
                          [ids])["n"] if ids else 0
        rows = fetch_all(
            "SELECT c.case_uid, max(c.judgment_year) AS year, count(*) AS mentions FROM case_legal_reference_links l "
            "JOIN legal_cases c ON c.id = l.case_id WHERE l.ref_id = ANY(%s) GROUP BY 1 "
            "ORDER BY year DESC NULLS LAST, mentions DESC LIMIT %s", [ids, max(1, min(int(limit), 40))]) if ids else []
        by_year = fetch_all(
            "SELECT (c.judgment_year / 10) * 10 AS decade, count(DISTINCT c.id) AS n FROM case_legal_reference_links l "
            "JOIN legal_cases c ON c.id = l.case_id WHERE l.ref_id = ANY(%s) AND c.judgment_year IS NOT NULL "
            "GROUP BY 1 ORDER BY 1", [ids]) if ids else []
        entries = [{"case_uid": r["case_uid"], "score": 0.5, "routes": [], "match_types": [], "found_by": [],
                    "passages": []} for r in rows]
        out.update(level=kind, method="recorded_reference",
                   matched_as=[" ".join(str(r["ref_name"]).split()) for r in refs],
                   method_note="These are the judgments this corpus records as referring to it, most recent first. "
                               "The record was made automatically from each judgment's text.",
                   judgments={"total": int(total), "total_is_floor": False,
                              "results": research_search.cards(matter, p, entries, frame)},
                   by_decade=[{"decade": int(r["decade"]), "judgments": int(r["n"])} for r in by_year])
        searched = ["supreme_court_judgments"]
    out["coverage"] = coverage.build(searched)
    return to_jsonable(out)


def extraction_act(text: str) -> str:
    from Backend.casespace import extraction

    name = " ".join(str(text or "").split()).rstrip(".")
    return extraction._ACT_NAMES.get(name.casefold(), name)


def judicial_context(matter_uid: str, judge: str, *, topic: str | None = None, limit: int = 10,
                     who: Principal | None = None) -> dict[str, Any]:
    matter, p = access.reader(matter_uid, who)
    name = " ".join(str(judge or "").split())
    name = re.sub(r"^(?:hon'?ble\s+)?(?:mr\.?\s+|ms\.?\s+|mrs\.?\s+)?(?:justice|j\.)\s+", "", name, flags=re.IGNORECASE)
    if len(name) < 3:
        raise FieldError("Name the judge.")
    stats = fetch_one("SELECT count(*) AS n, count(*) FILTER (WHERE cardinality(judges) > 0) AS with_judges, "
                      "count(*) FILTER (WHERE bench IS NOT NULL AND bench <> '') AS with_bench, "
                      "count(*) FILTER (WHERE outcome IS NOT NULL AND outcome <> '') AS with_outcome FROM legal_cases")
    from Backend.search.research_search_service import search as corpus_search

    query = f"\"Justice {name}\"" + (f" {planning.core(topic)}" if topic else "")
    found = corpus_search(query, None, mode="research", limit=max(1, min(int(limit), 30)))
    entries = [{"case_uid": r["case_uid"], "score": float(r.get("score") or 0), "routes": ["exact_phrase"],
                "match_types": [], "found_by": [{"route": "exact_phrase", "query": query}],
                "passages": [{"paragraph_number": x.get("paragraph_number"), "page_number": x.get("page_number"),
                              "snippet": " ".join(str(x.get("snippet") or "").split())[:420]}
                             for x in (r.get("paragraphs") or [])[:2] if x.get("snippet")]}
               for r in found.get("results") or [] if r.get("case_uid")]
    frame = framing.frame(matter_uid, who=p)
    cards = research_search.cards(matter, p, entries, frame)
    for card in cards:
        card["why"] = [{"kind": "text_mention",
                        "text": f"Its text mentions “Justice {name}”. A mention is not authorship: the judge may "
                                "be cited, quoted or referred to."}]
        card["category"] = "research_lead"
    return to_jsonable({
        "judge": name, "topic": topic,
        # No statistics, and why. The numbers are the corpus's own.
        "statistics": None,
        "statistics_unavailable": {
            "reason": "No statistics are shown. The bench is recorded for too few judgments in this corpus, and "
                      "unreliably; and no judgment's outcome is recorded. A count of “granted” and “refused” "
                      "could not be made honestly from this data.",
            "judgments": int(stats["n"]), "with_a_recorded_bench": int(stats["with_judges"]),
            "with_a_recorded_outcome": int(stats["with_outcome"]),
        },
        "mentions": {"total": found.get("total_cases"), "total_is_floor": found.get("total_is_floor"),
                     "criteria": f"Supreme Court judgments in this corpus whose text contains “Justice {name}”"
                                 + (f" and the words of “{topic}”" if topic else ""),
                     "results": cards},
        "note": "These are judgments that mention the name, for reading. Nothing here describes how a judge "
                "decides, and nothing here predicts a decision.",
        "coverage": coverage.build(["supreme_court_judgments"]),
    })
