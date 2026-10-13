"""Potential contradictions and gaps: things in a matter's own papers that a
lawyer should look at.

    detect(matter, actor=...)       look for events told differently, and for gaps
    view(matter_uid)                everything to review: recorded contradictions,
                                    details whose sources disagree, and gaps

**Nothing here says a contradiction exists.** It says two sources seem to
describe the same thing and differ, shows both passages and why they seem to be
about the same thing, and leaves the rest to the lawyer: confirm, dismiss, add
an explanation, link to an issue, mark as used in an argument, or come back to
it. The word is "potential" until a lawyer changes it, and the record's `state`
is the lawyer's to change (`records.update`).

Two kinds of thing are found, both by plain comparison — no model decides
what conflicts:

* **A detail whose sources disagree** (an arrest date given as 14 March by the
  FIR and 16 March by an order) is already known to the context layer. It is
  shown here beside the rest and settled there (`facts.resolve`), so there is
  one place it is true or not.
* **An event told twice with a different date or time.** Two recorded events
  whose descriptions share most of their words, from different sources, with
  dates or times that differ. Recorded as a potential contradiction with both
  sides and the shared words that made them look alike.

**A gap is a suggestion that something may be missing**, not a finding that it
is: the papers mention CCTV footage and no such document is in the matter; an
issue has no authority linked to it; an argument has no evidence linked to it;
the chronology has a long silence. Each is recorded once and can be dismissed.
"""
from __future__ import annotations

import re
from typing import Any

from Backend.authz import guard, resources as res
from Backend.authz.principal import Principal
from Backend.authz.resources import Resource
from Backend.casespace import facts, fields, records, scope as cs_scope
from Backend.db import db_cursor, to_jsonable

_WORD = re.compile(r"[a-z]{3,}")
_STOP = frozenset("""the and was were has had have that this with from for not but are his her their its into upon
which who whom when where then than been being about after before said stated states state told also""".split())
#: Two descriptions are taken to be about the same event at this overlap.
SAME_EVENT = 0.55
#: A silence in the chronology longer than this many days is worth a look.
SILENCE_DAYS = 180

#: Things a case paper mentions that are usually a document of their own.
_EVIDENCE = {
    "CCTV footage": (r"\bcctv\b|\bfootage\b", r"cctv|footage|video"),
    "a medical report": (r"\bmedical (?:report|examination|certificate)\b|\bmlc\b|\bpost-?mortem\b",
                         r"medical|mlc|post.?mortem|injury"),
    "a forensic report": (r"\bforensic\b|\bfsl\b|\bballistic", r"forensic|fsl|ballistic"),
    "call detail records": (r"\bcall (?:detail )?records?\b|\bcdr\b", r"call|cdr"),
    "a seizure memo": (r"\bseizure memo\b|\brecovery memo\b|\bpanchnama\b", r"seizure|recovery|panchnama"),
    "a witness statement": (r"\bstatement (?:of|under section)\b|\bu/s 161\b|\bu/s 164\b", r"statement|161|164"),
}


def _words(text: str) -> set[str]:
    return {w for w in _WORD.findall(str(text or "").casefold()) if w not in _STOP}


def _side(view: dict[str, Any], value: str | None) -> dict[str, Any]:
    source = view["source"]
    return {"value": value, "quote": source.get("quote"), "document_uid": source.get("document_uid"),
            "document_title": source.get("title"), "page": source.get("page"),
            "source_label": source.get("label"), "record_uid": view.get("record_uid")}


def _event_pairs(matter: Resource, cur) -> int:
    """Events told twice with a different date or time."""
    cur.execute("SELECT id, record_uid::text AS record_uid, kind, title, body, state, date_text, occurred_on, data, "
                "status, standing, origin, method, model_name, document_id, page_number, quote, source_type, "
                "source_uid, source_label, event_uid::text AS event_uid, version, created_at, updated_at, "
                "confirmed_at FROM matter_records WHERE matter_id = %s AND kind = 'timeline_event' "
                "AND standing = 'current' ORDER BY id", [matter.id])
    rows = [dict(r) for r in cur.fetchall()]
    # Which paper each telling is in, so each side can name it. Who may see the
    # finding is decided against the reader, when it is read (`records.visible`).
    docs = cs_scope.document_index(matter, [r["document_id"] for r in rows])
    made = 0
    for i, a in enumerate(rows):
        for b in rows[i + 1:]:
            if a["document_id"] is not None and a["document_id"] == b["document_id"] \
                    and a["page_number"] == b["page_number"]:
                continue                                    # one passage is not two tellings
            wa, wb = _words(f"{a['title']} {a['body'] or ''}"), _words(f"{b['title']} {b['body'] or ''}")
            if len(wa) < 3 or len(wb) < 3:
                continue
            shared = wa & wb
            if len(shared) / min(len(wa), len(wb)) < SAME_EVENT:
                continue
            ta, tb = (a["data"] or {}).get("time"), (b["data"] or {}).get("time")
            na, nb = fields.parse_time(ta or ""), fields.parse_time(tb or "")
            if a["occurred_on"] and b["occurred_on"] and a["occurred_on"] != b["occurred_on"]:
                dimension, va, vb = "date", a["date_text"], b["date_text"]
            elif na and nb and na != nb and a["occurred_on"] == b["occurred_on"]:
                dimension, va, vb = "time", ta, tb
            else:
                continue
            va_view = records._view({**a, "created_by": None, "updated_by": None, "confirmed_by": None}, docs)
            vb_view = records._view({**b, "created_by": None, "updated_by": None, "confirmed_by": None}, docs)
            first, second = sorted((a["record_uid"], b["record_uid"]))
            row = records.insert(
                cur, matter, "contradiction",
                f"Two sources give a different {dimension} for what appears to be the same event",
                state="potential", status="suggested", origin="system", method="rule",
                data={"dimension": dimension,
                      "a": {**_side(va_view, va), "quote": a["quote"]}, "b": {**_side(vb_view, vb), "quote": b["quote"]},
                      "why_same": "Both passages describe it in the same words: " + ", ".join(sorted(shared)[:8]) + "."},
                dedupe_key=f"events:{first}:{second}:{dimension}", actor=None, action="detect")
            if row is not None:
                from Backend.casespace import links

                for uid in (a["record_uid"], b["record_uid"]):
                    links.add(cur, matter, "record", row["record_uid"], "record", uid, "concerns", status="suggested",
                              method="rule")
                made += 1
    return made


def _gap(cur, matter: Resource, key: str, title: str, gap_type: str, basis: str, *, origin: str = "system",
         document_id: int | None = None, page_number: int | None = None, quote: str | None = None) -> int:
    row = records.insert(cur, matter, "gap", title, state="open", status="suggested", origin=origin,
                         method="rule", data={"gap_type": gap_type, "basis": basis, "key": key},
                         document_id=document_id, page_number=page_number, quote=quote,
                         dedupe_key=f"gap:{key}", actor=None, action="detect")
    return 1 if row is not None else 0


def _gaps(matter: Resource, cur) -> int:
    made = 0
    # Evidence the papers mention that is not among the documents. Each
    # mention is kept with the paper it is in, so the gap is shown to those who
    # may read that paper and leaves with it.
    names = cs_scope.document_names(matter)
    cur.execute("SELECT title, body, quote, document_id, page_number FROM matter_records WHERE matter_id = %s "
                "AND standing = 'current' AND kind IN ('timeline_event', 'evidence', 'order', 'hearing') ORDER BY id",
                [matter.id])
    said = [(f"{r['title']} {r['body'] or ''} {r['quote'] or ''}", r["document_id"], r["page_number"])
            for r in cur.fetchall()]
    cur.execute("SELECT value_text, quote, document_id, page_number FROM matter_facts WHERE matter_id = %s "
                "AND standing = 'current' ORDER BY id", [matter.id])
    said += [(f"{r['value_text']} {r['quote'] or ''}", r["document_id"], r["page_number"]) for r in cur.fetchall()]
    for thing, (mentioned, present) in _EVIDENCE.items():
        if re.search(present, names):
            continue
        for text, document_id, page in said:
            hit = re.search(mentioned, text, re.IGNORECASE)
            if hit is None:
                continue
            around = " ".join(text[max(0, hit.start() - 80):hit.end() + 80].split())
            made += _gap(cur, matter, f"evidence:{thing}", f"The papers mention {thing}; none is in this CaseSpace",
                         "evidence", "It is mentioned in the matter and no document of that kind has been uploaded.",
                         origin="document" if document_id is not None else "system", document_id=document_id,
                         page_number=page, quote=around)
            break
    # An issue nobody has found an authority for; an argument with nothing behind it.
    cur.execute(
        """
        SELECT r.record_uid::text AS uid, r.kind, r.title,
               EXISTS (SELECT 1 FROM matter_links l JOIN matter_records o ON o.record_uid::text =
                         CASE WHEN l.from_uid = r.record_uid::text THEN l.to_uid ELSE l.from_uid END
                       WHERE l.matter_id = r.matter_id AND 'record' IN (l.from_type, l.to_type)
                         AND r.record_uid::text IN (l.from_uid, l.to_uid) AND o.kind = 'authority') AS has_authority,
               EXISTS (SELECT 1 FROM matter_links l WHERE l.matter_id = r.matter_id
                         AND r.record_uid::text IN (l.from_uid, l.to_uid)
                         AND (l.from_type IN ('document', 'field') OR l.to_type IN ('document', 'field')
                              OR EXISTS (SELECT 1 FROM matter_records o WHERE o.kind = 'evidence'
                                         AND o.record_uid::text IN (l.from_uid, l.to_uid)))) AS has_evidence
        FROM matter_records r
        WHERE r.matter_id = %s AND r.standing = 'current'
              AND ((r.kind = 'issue' AND r.state IN ('open', 'researching')) OR (r.kind = 'argument'))
        """, [matter.id])
    for row in cur.fetchall():
        if row["kind"] == "issue" and not row["has_authority"]:
            made += _gap(cur, matter, f"research:{row['uid']}", f"No authority is linked to the issue “{row['title'][:120]}”",
                         "research", "The issue is open and no authority has been linked to it yet.")
        if row["kind"] == "argument" and not row["has_evidence"]:
            made += _gap(cur, matter, f"argument:{row['uid']}",
                         f"No evidence or document is linked to the argument “{row['title'][:120]}”", "argument",
                         "The argument states a proposition and nothing in the matter is linked as its support.")
    # A long silence in the chronology.
    cur.execute("SELECT occurred_on FROM matter_records WHERE matter_id = %s AND standing = 'current' "
                "AND occurred_on IS NOT NULL AND kind IN ('timeline_event', 'hearing', 'order') ORDER BY occurred_on",
                [matter.id])
    dates = [r["occurred_on"] for r in cur.fetchall()]
    for earlier, later in zip(dates, dates[1:]):
        if (later - earlier).days > SILENCE_DAYS:
            made += _gap(cur, matter, f"timeline:{earlier.isoformat()}:{later.isoformat()}",
                         f"Nothing is recorded between {earlier:%d %B %Y} and {later:%d %B %Y}", "timeline",
                         f"The chronology has no entry for {(later - earlier).days} days.")
    return made


def detect(matter: Resource, *, actor: Principal | None = None) -> dict[str, int]:
    """Look, by comparison alone, for events told differently and for gaps.
    Safe to run again: each finding is recorded once."""
    with db_cursor(commit=True) as cur:
        facts._lock(cur, matter)
        return {"contradictions": _event_pairs(matter, cur), "gaps": _gaps(matter, cur)}


def run(matter_uid: str, *, who: Principal | None = None) -> dict[str, Any]:
    """A lawyer asks Madhav to look now."""
    p = who or guard.principal()
    matter = guard.require("matter.view", res.matter(matter_uid), who=p)
    guard.require("section.edit", res.section(matter, "contradictions"), who=p, not_found=False)
    found = detect(matter, actor=p)
    return {**found, **view(matter_uid, who=p)["counts"]}


def view(matter_uid: str, *, who: Principal | None = None) -> dict[str, Any]:
    """Everything to review, in one place."""
    p = who or guard.principal()
    matter = guard.require("matter.view", res.matter(matter_uid), who=p)
    rows, docs = records.rows_for(matter, p, kinds=["contradiction", "gap"], sort="created", order="desc")
    found = [records._view(r, docs) for r in rows]
    conflicts = []
    if guard.check("section.view", res.section(matter, facts.SECTION), who=p).allowed:
        grouped, fact_docs = facts._current(matter, p)
        resolutions = facts._resolutions(int(matter.id))
        for key, values in grouped.items():
            fv = facts._field_view(facts._field_for(key, values), values, fact_docs, resolutions, 0)
            if fv["state"] == "conflicting":
                conflicts.append({"type": "detail", "field_key": key, "title": f"{fv['label']}: sources give "
                                  "different values", "state": "potential", "values": fv["values"],
                                  "dimension": fv["type"] if fv["type"] in ("date", "time") else "statement"})
    contradictions = [v for v in found if v["kind"] == "contradiction"]
    gaps = [v for v in found if v["kind"] == "gap"]
    return to_jsonable({
        "matter_uid": matter.uid,
        "contradictions": contradictions, "conflicting_details": conflicts, "gaps": gaps,
        "counts": {
            "potential": sum(1 for v in contradictions if v["state"] in ("potential", "revisit")) + len(conflicts),
            "reviewed": sum(1 for v in contradictions if v["state"] in ("confirmed", "dismissed", "incorporated")),
            "gaps_open": sum(1 for v in gaps if v["state"] == "open"),
        },
        "may_review": guard.check("section.edit", res.section(matter, "contradictions"), who=p).allowed,
    })
