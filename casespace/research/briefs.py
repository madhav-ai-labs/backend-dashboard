"""The research brief: one judgment, read for one matter.

    brief(matter_uid, case_uid, question=...) -> identity, the court's words, Madhav's analysis, relevance, what to check

A brief answers "what is this, why does it matter here, and what should I
check before relying on it" without making the lawyer read the whole judgment
first. It is assembled, not generated: nothing in this module asks a model.

It keeps four things apart, because confusing them is the failure the
specification is written against (§12):

* **identity** is what the corpus records about the judgment: its name, court,
  date, citation, and the Acts and Articles it refers to;
* **the court's words** are paragraphs of the judgment, quoted, each with its
  paragraph number, chosen because they bear on the question asked;
* **Madhav's analysis** is the existing Research Mode's stored analyses of
  this judgment, read from its archive exactly as that mode stores them, each
  with the verification its own pipeline gave it and whether the judgment has
  changed since. They are Madhav's reading of the judgment, labelled as that,
  and never placed among the court's words;
* **relevance to this matter** is a list of plain facts: the same Act, how
  often it is cited, how recent it is.

What the corpus cannot say is said: the outcome and the procedural posture of
a judgment are not recorded here, and a brief does not guess them.
"""
from __future__ import annotations

from typing import Any

from Backend.authz.principal import Principal
from Backend.casespace.facts import ContextError
from Backend.casespace.research import access, coverage, framing
from Backend.casespace.research import search as research_search
from Backend.db import db_cursor, to_jsonable

#: Which stored analysis answers which part of a brief, and what it is called.
ANALYSES: tuple[tuple[str, str, str], ...] = (
    ("quick-brief", "overview", "What the judgment is about"),
    ("judgements", "decision", "What the court decided"),
    ("legal-test", "reasoning", "The test the court applied"),
    ("key-points", "reasoning", "Key points"),
    ("fact-vs-law", "facts", "Facts and law"),
    ("arguments", "arguments", "The arguments made"),
    ("citations", "authorities", "Authorities the court relied on"),
    ("weakness", "limits", "Limits and weaknesses"),
    ("strategy", "use", "How it might be used"),
)
DEPTHS: dict[str, tuple[str, ...]] = {
    "20_seconds": ("overview",),
    "2_minutes": ("overview", "decision", "reasoning", "facts"),
    "detailed": ("overview", "decision", "reasoning", "facts", "arguments", "authorities", "limits", "use"),
}


def _passages(case_uid: str, question: str | None) -> list[dict[str, Any]]:
    """The paragraphs of the judgment that bear on the question: its own words."""
    from Backend.research.retrieval import retrieve_evidence

    found = retrieve_evidence(case_uid, question or "the issue decided, the holding and the reasons", None, limit=6)
    out = []
    for p in found.get("passages") or []:
        text = " ".join(str(p.get("text") or "").split())
        if text:
            out.append({"paragraph_number": p.get("paragraph_number"), "paragraph_numbers": p.get("paragraph_numbers"),
                        "page_start": p.get("page_start"), "page_end": p.get("page_end"), "text": text[:1800],
                        "category": "source_extraction"})
    return out


def _analyses(case_uid: str) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """The existing Research Mode's stored analyses of this judgment."""
    from Backend.research import archive, source_version

    source = source_version.current_source_version(case_uid)
    stored = {p["preset"]: p for p in archive.summary(case_uid, source, include_content=True)["presets"]}
    out, counts = [], {"available": 0, "missing": 0, "stale": 0}
    for preset, part, label in ANALYSES:
        entry = stored.get(preset) or {"state": "missing"}
        if entry["state"] in ("missing", "generating"):
            counts["missing"] += 1
            out.append({"preset": preset, "part": part, "label": label, "state": entry["state"]})
            continue
        counts["available"] += 1
        counts["stale"] += entry["state"] != "current"
        analysis = entry.get("analysis") or {}
        verification = analysis.get("verification") or {}
        out.append({
            "preset": preset, "part": part, "label": label, "state": entry["state"],
            "category": "ai_summary", "text": analysis.get("answer") or "",
            "verification_status": verification.get("verification_status") or "unverified",
            "evidence": [{k: e.get(k) for k in ("evidence_id", "paragraph_number", "page_number", "text")}
                         for e in (analysis.get("evidence") or [])][:8],
            "generated_at": (entry.get("provenance") or {}).get("generated_at"),
            "model": (entry.get("provenance") or {}).get("model_version"),
        })
    return out, counts


def brief(matter_uid: str, case_uid: str, *, question: str | None = None, question_uid: str | None = None,
          run_uid: str | None = None, who: Principal | None = None) -> dict[str, Any]:
    matter, p = access.reader(matter_uid, who)
    meta = research_search.case_meta([case_uid]).get(case_uid)
    if meta is None:
        raise ContextError("not_found", "That judgment is not in the corpus on this deployment.", status=404)
    frame = framing.frame(matter_uid, who=p)
    refs = research_search.references([case_uid]).get(case_uid, [])
    cited = research_search.cited_by([case_uid]).get(case_uid, 0)
    entry = {"case_uid": case_uid, "found_by": [], "routes": []}
    analyses, counts = _analyses(case_uid)
    words = _passages(case_uid, question)
    by_part: dict[str, list[dict[str, Any]]] = {}
    for a in analyses:
        if a.get("text"):
            by_part.setdefault(a["part"], []).append(a)
    saved = research_search.saved_state(matter, p, [case_uid]).get(case_uid)
    treated = research_search.treatment_summary([case_uid]).get(case_uid)
    check = ["Read the passages in the judgment itself before relying on them."]
    if not treated:
        check.append("How later judgments treat this authority has not been checked yet.")
    check.append("Its outcome and procedural posture are not recorded in this corpus: read them from the judgment.")
    if counts["missing"] == len(ANALYSES):
        check.append("Madhav has not analysed this judgment yet. Open it in Research Mode to have it analysed; "
                     "until then this brief is the judgment's own passages.")
    if access.may_edit(matter, p):
        question_id, run_id = None, None
        if question_uid or run_uid:
            from Backend.casespace.research.items import _ids

            question_id, run_id = _ids(matter, question_uid, run_uid)
        with db_cursor(commit=True) as cur:
            access.record(cur, matter, p, "result_opened", question_id=question_id, run_id=run_id, case_uid=case_uid)
    return to_jsonable({
        "case_uid": case_uid, "identity": {**meta, "references": refs, "cited_by": cited, "source_class": "primary",
                                            "category": "source_extraction"},
        "question": question,
        # The court's own words. Nothing Madhav wrote is in this list.
        "court_words": words,
        # Madhav's reading of the judgment, from the existing analyses. Never the court's language.
        "madhav_analysis": analyses, "analysis_available": counts,
        "depths": {name: [a for part in parts for a in by_part.get(part, [])] for name, parts in DEPTHS.items()},
        "relevance": research_search.why(entry, meta, refs, cited, frame),
        "treatment": treated or {"status": "not_checked"},
        "saved": saved, "unavailable": ["outcome", "procedural_posture", "bench", "dissent"],
        "check_before_relying": check,
        "open_in": {"research_mode": f"/research/{case_uid}", "viewer": f"/case/{case_uid}"},
        "coverage": coverage.build(["supreme_court_judgments"]),
    })
