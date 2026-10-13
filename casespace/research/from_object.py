"""Research from something in the matter: a detail, a record, a passage, a sentence of a draft.

    suggest(matter_uid, type, uid=..., text=...) -> research questions that could be asked, none created

"Research this" on a potential contradiction, a hearing note, an evidence item
or a detail offers questions worth asking. They are suggestions. Nothing is
created until a lawyer picks one (`questions.create`, which records where it
came from), and nothing here is a legal conclusion: a question about whether a
discrepancy is material does not say that it is.

The questions are made by fixed templates from what kind of thing it is, not
from who is in it. A question about a discrepancy in the time of an arrest is
written about "a discrepancy in the time of an event between two accounts",
without the names, the place or the date. That keeps a research question about
the law, and keeps the matter's particulars out of anything a question is later
used for.

The thing itself must be one the person may see; otherwise it is as if it were
not there.
"""
from __future__ import annotations

import re
from typing import Any

from Backend.authz import guard, resources as res
from Backend.authz.principal import Principal
from Backend.casespace import facts, fields, records
from Backend.casespace.facts import ContextError
from Backend.casespace.fields import FieldError
from Backend.casespace.research import access, planning

TYPES: tuple[str, ...] = ("record", "field", "passage", "draft_sentence")
NOTE = "These are questions you could research. None has been added, and none is a conclusion."

_DIMENSION_WORDS = {"date": "the date", "time": "the time", "location": "the place", "identity": "the identity of a "
                    "person", "sequence": "the order of events", "quantity": "a quantity", "statement": "a statement",
                    "medical": "the medical evidence", "evidence": "the evidence", "charge": "the charge",
                    "order": "an order", "relationship": "a relationship", "procedural_status": "the procedural "
                    "position", "other": "the facts"}
_FIELD_QUESTIONS: dict[str, tuple[str, ...]] = {
    "arrest_date": ("What is the effect of a delay between arrest and production before a magistrate?",
                    "When does the period of custody since arrest weigh in favour of bail?"),
    "custody_since": ("When does prolonged custody as an undertrial weigh in favour of bail?",
                      "When does the right to default bail arise from the period of custody?"),
    "custody_status": ("What considerations govern bail for an accused in judicial custody?",),
    "fir_date": ("What is the effect of delay in lodging the first information report?",
                 "When is delay in lodging the FIR treated as explained?"),
    "incident_date": ("What is the effect of a gap between the incident and the first information report?",),
    "case_stage": ("How does the stage of the case affect the grant of bail?",),
    "relief_sought": ("What must be shown to obtain this relief?",),
    "allegations": ("What are the ingredients of the offence alleged?",),
}
_WHETHER = re.compile(r"(?i)\b(whether\b[^.?!\n]{12,300})[.?!]?")
_ASKED = re.compile(r"(?i)\bcourt\s+(?:asked|enquired|inquired|wanted to know|queried)\s+(?:the\s+\w+\s+)?"
                    r"((?:whether|if|how|why|what)\b[^.?!\n]{8,300})")
_EVIDENCE = re.compile(r"(?i)\b(cctv footage|medical report|post-?mortem report|forensic report|fsl report|"
                       r"call detail records?|seizure memo|recovery memo|dying declaration|confession|"
                       r"test identification parade|electronic record|site plan)\b")


def _q(question: str, basis: str) -> dict[str, str]:
    return {"question": " ".join(question.split()), "basis": basis, "category": "question"}


def _from_record(row: dict[str, Any]) -> tuple[list[dict[str, str]], str]:
    kind, data, title = row["kind"], row.get("data") or {}, row["title"]
    label = records.KINDS[kind].label
    out: list[dict[str, str]] = []
    if kind == "contradiction":
        what = _DIMENSION_WORDS.get(str(data.get("dimension") or "other"), "the facts")
        basis = "A potential inconsistency between two sources in this matter. It is not established that they conflict."
        out = [_q(f"When is a discrepancy in {what} between two accounts of the same event treated as a material "
                  f"contradiction?", basis),
               _q(f"When are discrepancies in {what} treated as minor and disregarded?", basis),
               _q("When does a contradiction between a first information report and a later statement affect the "
                  "credibility of the witness?", basis)]
    elif kind == "gap":
        thing = _EVIDENCE.search(f"{title} {data.get('basis') or ''} {row.get('quote') or ''}")
        basis = "A possible gap in this matter's papers. It is a suggestion that something may be missing."
        if thing:
            name = thing.group(1).lower()
            out = [_q(f"What is the effect of the prosecution not producing {name}?", basis),
                   _q(f"When is an adverse inference drawn for the non-production of {name}?", basis)]
        else:
            out = [_q("When is an adverse inference drawn for withholding the best available evidence?", basis)]
    elif kind == "hearing":
        text = " ".join(str(data.get(k) or "") for k in ("outcome", "observations", "notes", "purpose"))
        basis = "Read from the note of a hearing in this matter. Check that it is the question the court raised."
        for m in list(_ASKED.finditer(text)) + list(_WHETHER.finditer(text)):
            question = m.group(1).strip().rstrip(".")
            question = question[0].upper() + question[1:] + "?"
            if not any(o["question"].casefold() == question.casefold() for o in out):
                out.append(_q(question, basis))
    elif kind == "issue":
        out = [_q(title if title.rstrip().endswith("?") else f"{title.rstrip('.')}?",
                  "An issue recorded in this matter.")]
    elif kind == "evidence":
        what = (data.get("evidence_type") or "").strip() or (_EVIDENCE.search(title) or [None, "this kind of evidence"])[1]
        basis = "An evidence item in this matter. Nothing here says it is admissible, reliable or conclusive."
        out = [_q(f"When is {what.lower()} admissible in evidence, and what must be proved first?", basis),
               _q(f"What weight have courts given to {what.lower()}?", basis),
               _q(f"When has {what.lower()} been held insufficient or unreliable?", basis)]
    elif kind == "argument":
        basis = "An argument recorded in this matter. It is a proposition to be supported, not one that is."
        out = [_q(f"What authorities support the proposition: {title.rstrip('.')}?", basis),
               _q(f"What authorities are to the contrary of the proposition: {title.rstrip('.')}?", basis)]
    elif kind == "authority":
        basis = "An authority saved in this matter."
        out = [_q(f"How have later judgments treated {title}?", basis)]
    elif kind in ("order", "timeline_event"):
        text = f"{title} {row.get('body') or ''}"
        for m in _WHETHER.finditer(text):
            out.append(_q(m.group(1).strip().rstrip(".").capitalize() + "?", f"Read from a {label.lower()} in this matter."))
    return out[:5], label


def suggest(matter_uid: str, type_: str, *, uid: str | None = None, text: str | None = None,
            who: Principal | None = None) -> dict[str, Any]:
    matter, p = access.reader(matter_uid, who)
    if type_ not in TYPES:
        raise FieldError(f"Research cannot start from a '{type_}'.")
    source: dict[str, Any]
    suggestions: list[dict[str, str]] = []
    if type_ == "record":
        row, _docs = records._load(matter, str(uid or ""), p)       # 404 if not theirs to see
        suggestions, label = _from_record(row)
        source = {"type": "record", "uid": row["record_uid"], "label": label, "kind": row["kind"]}
    elif type_ == "field":
        f = fields.get(str(uid or ""))
        if not guard.check("section.view", res.section(matter, facts.SECTION), who=p).allowed:
            raise ContextError("not_found", "That is not on this matter.", status=404)
        view = facts.field_view(matter_uid, f.key, who=p)
        if view.get("state") == "unknown":
            raise ContextError("not_found", "Nothing is recorded for that detail that you may read.", status=404)
        basis = f"The {f.label.lower()} recorded for this matter. Its source is on the detail itself."
        templates = list(_FIELD_QUESTIONS.get(f.key, ()))
        if f.key == "provisions":
            values = view["value"] if isinstance(view.get("value"), list) else [view.get("value")]
            for value in [v["value"] for v in values if v][:2]:
                templates += [f"What are the ingredients of an offence under {value}?",
                              f"What considerations govern bail in a case under {value}?"]
        suggestions = [_q(t, basis) for t in templates][:5]
        source = {"type": "field", "uid": f.key, "label": f.label}
    else:
        passage = " ".join(str(text or "").split())
        if len(passage) < 12:
            raise FieldError("Select the words to research.")
        if len(passage) > 600:
            raise FieldError("Select a shorter passage: at most 600 characters.")
        point = planning.core(passage).rstrip(".")
        if type_ == "draft_sentence":
            basis = "A sentence of a draft. It is a proposition to be supported; nothing here verifies it."
            suggestions = [_q(f"What authorities support the proposition that {point[0].lower() + point[1:]}?", basis),
                           _q(f"What authorities are to the contrary of the proposition that "
                              f"{point[0].lower() + point[1:]}?", basis)]
            source = {"type": "artifact", "uid": str(uid or ""), "label": "A sentence of a draft"}
        else:
            basis = "A passage selected in one of this matter's documents. The document remains its source."
            terms = " ".join(planning.key_terms(passage, 6))
            suggestions = [_q(f"What is the legal significance of: {terms}?", basis)]
            for m in _WHETHER.finditer(passage):
                suggestions.append(_q(m.group(1).strip().capitalize() + "?", basis))
            source = {"type": "document", "uid": str(uid or ""), "label": "A passage of a document"}
            if uid:
                from Backend.casespace import scope as cs_scope

                if cs_scope.visible_document(matter, p, str(uid)) is None:
                    raise ContextError("not_found", "That document is not in this matter.", status=404)
    return {"source": source, "suggestions": suggestions, "note": NOTE,
            "none_found": None if suggestions else "Nothing in it reads as a question to research. Write the "
                                                   "question yourself.",
            "may_create": access.may_edit(matter, p)}
