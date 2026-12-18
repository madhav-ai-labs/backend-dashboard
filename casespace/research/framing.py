"""The frame: what a matter says about itself that shapes a research question.

    frame(matter_uid)   -> the forum, the stage, the provisions, the issues, each with its source

Research inside a matter should not make the lawyer repeat the court, the
stage or the sections. The frame is those things, read from the matter's
recorded details as the person asking may see them.

It is deliberately small. A research question is about the law, not about the
client: the frame carries **no document text and no party name**. Only the
fields listed in `FRAME_FIELDS` are ever in it, and the task profile it is read
under (`research_frame`) admits no passages at all. A detail whose sources
disagree is named as unsettled and left out, like everywhere else.

`pack()` gives the same frame as a context pack, for the one place it reaches a
model (a research position). Rendering the pack is what marks the job as
carrying a matter's content.
"""
from __future__ import annotations

import re
from typing import Any

from Backend.authz import guard, resources as res
from Backend.authz.principal import Principal
from Backend.casespace import context as cs_context, facts, fields, scope as cs_scope

#: The recorded details that frame a legal question. No party, no person, no
#: free narrative of what happened.
FRAME_FIELDS: tuple[str, ...] = ("court", "court_level", "jurisdiction", "state", "case_type", "case_sub_type",
                                 "case_stage", "provisions", "relief_sought", "custody_status")
#: Names an Act is known by in the corpus's reference table, by how a section
#: is usually written in case papers.
ACT_NAMES: dict[str, str] = {
    "ipc": "Indian Penal Code, 1860", "crpc": "Code of Criminal Procedure", "cpc": "Code of Civil Procedure, 1908",
    "bns": "Bharatiya Nyaya Sanhita", "bnss": "Bharatiya Nagarik Suraksha Sanhita",
    "bsa": "Bharatiya Sakshya Adhiniyam", "evidence act": "Indian Evidence Act, 1872", "ndps act": "NDPS Act",
    "ni act": "Negotiable Instruments Act", "pmla": "Prevention of Money Laundering Act", "arms act": "Arms Act",
    "pocso act": "POCSO Act", "it act": "Information Technology Act",
}
def _act_terms() -> dict[str, str]:
    """Every spelling an Act is matched by, to the one name the corpus uses.

    ⚠️ **The abbreviations alone are not enough, and this was a real defect
    (fixed 18 Dec 2026).** The table above was keyed only by how a section is
    written in case papers (`crpc`, `ipc`), so `acts_of` could not recognise
    the very strings it returns: `acts_of(["Code of Criminal Procedure"])` was
    `[]`, and so was `acts_of(["Indian Penal Code, 1860"])`. A matter whose
    provisions spell the Act out -- which is how the corpus names it, and what
    the provision page needs in order to match `legal_references` -- therefore
    had no Acts at all, so `compare.table()`'s `shared_acts` was always empty
    and its Provisions row always said "No Act is recorded on both sides".

    So each Act is matched by its abbreviation, by its full name, and by that
    name without a trailing year ("Indian Penal Code" for "Indian Penal Code,
    1860"), all mapping to the single corpus spelling.
    """
    terms: dict[str, str] = {}
    for short, name in ACT_NAMES.items():
        for term in (short, name, name.split(",")[0].strip()):
            terms.setdefault(term.casefold(), name)
    return terms


_ACT_TERMS = _act_terms()
# Longest first, so "Indian Penal Code, 1860" wins over "Indian Penal Code" and
# one provision does not yield the same Act twice under two spellings.
_ACT_IN = re.compile(r"\b(" + "|".join(re.escape(t) for t in sorted(_ACT_TERMS, key=len, reverse=True)) + r")\b",
                     re.IGNORECASE)


def acts_of(provisions: list[str]) -> list[str]:
    """The Acts a list of provisions belongs to, as the corpus names them."""
    out: list[str] = []
    for text in provisions:
        for m in _ACT_IN.finditer(str(text)):
            name = _ACT_TERMS[m.group(1).casefold()]
            if name not in out:
                out.append(name)
    return out


def _open(matter_uid: str, who: Principal | None):
    try:
        return cs_scope.open_scope(matter_uid, "research_frame", who=who)
    except guard.AccessDenied:
        return None


def frame(matter_uid: str, *, who: Principal | None = None) -> dict[str, Any]:
    """The matter's frame, as this person may see it. Empty parts are empty:
    a matter with nothing recorded frames nothing, and research still works."""
    p = who or guard.principal()
    matter = guard.require("matter.view", res.matter(matter_uid), who=p)
    scope = _open(matter_uid, p)
    items: list[dict[str, Any]] = []
    unsettled: list[str] = []
    if scope is not None and guard.check("section.view", res.section(matter, facts.SECTION), who=p).allowed:
        known, conflicting = facts.for_task(scope)
        unsettled = [fields.get(k).label for k in conflicting if k in FRAME_FIELDS]
        for fact in known:
            if fact["field_key"] in FRAME_FIELDS:
                items.append({"key": fact["field_key"], "label": fact["name"], "value": fact["value"],
                              "status_label": fact["status"], "source": fact.get("source"),
                              "fact_uid": fact.get("fact_uid")})
    issues: list[dict[str, Any]] = []
    if guard.check("section.view", res.section(matter, "issues"), who=p).allowed:
        from Backend.casespace import records

        rows, docs = records.rows_for(matter, p, kinds=["issue"], sort="updated", order="desc")
        issues = [{"record_uid": r["record_uid"], "title": r["title"], "state": r["state"],
                   "status_label": records._view(r, docs)["status_label"]}
                  for r in rows if r["state"] in ("open", "researching")][:12]
    provisions = [i["value"] for i in items if i["key"] == "provisions"]
    have = {i["key"] for i in items}
    return {
        "matter_uid": matter.uid, "readable": scope is not None,
        "items": items, "provisions": provisions, "acts": acts_of(provisions),
        "court": next((i["value"] for i in items if i["key"] == "court"), None),
        "stage": next((i["value"] for i in items if i["key"] == "case_stage"), None),
        "case_type": next((i["value"] for i in items if i["key"] == "case_type"), None),
        "relief": next((i["value"] for i in items if i["key"] == "relief_sought"), None),
        "issues": issues,
        # Named, never chosen: the sources disagree about these.
        "unsettled": unsettled,
        "unknown": [fields.get(k).label for k in ("court", "case_stage", "provisions") if k not in have
                    and fields.get(k).label not in unsettled],
    }


def pack(matter_uid: str, tenant) -> cs_context.ContextPack | None:
    """The frame as a context pack, inside a job. None when the person the job
    is for may not frame research from this matter."""
    try:
        scope = cs_scope.for_job(tenant, {"matter_uid": matter_uid}, "research_frame")
    except guard.AccessDenied:
        return None
    known: list[dict[str, Any]] = []
    if guard.check("section.view", res.section(scope.matter, facts.SECTION), who=scope.principal).allowed:
        found, _conflicting = facts.for_task(scope)
        known = [f for f in found if f["field_key"] in FRAME_FIELDS]
    return cs_context.assemble(scope, facts=known)
