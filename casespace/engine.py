"""The context update engine: what to do with something newly learned.

    submit(matter, candidates, actor=..., batch_uid=...) -> what happened to each

Information reaches a matter from many places: a document that was read, an
order, a hearing note, a sentence in a drafting instruction, a research note.
For each value the engine answers the questions the CaseSpace specification
puts (section 45):

    Is it new?                      nothing is recorded for the field
    Does it match what is there?    another source for a value already held
    Does it update or conflict?     a different value, for a field that has one
    Must a person confirm it?       see below
    What does it touch?             the field's `affects`

and then does one of three things, never a fourth:

* **Records it** beside what is there, when it was read from the matter's own
  papers and nobody has stated otherwise. A new fact is usable at once, labelled
  as extracted. If it disagrees with another unconfirmed reading, both stand and
  the field is conflicting — shown as that, with both sources.
* **Proposes it**, when recording it would contradict a value a lawyer stated,
  or when it came from somewhere informal (a drafting instruction, a hearing
  note, research). A proposal changes nothing until a person accepts it.
* **Skips it**, when this source already said it, when a lawyer has rejected
  exactly this value, or when this same source's reading was already set aside
  in favour of another. A set-aside value arriving from a *new* source is news,
  and is considered again.

It never overwrites, and it never picks between two sources.
"""
from __future__ import annotations

import uuid
from typing import Any, Sequence

from Backend.authz.principal import Principal
from Backend.authz.resources import Resource
from Backend.casespace import facts, fields, proposals
from Backend.casespace.facts import Candidate
from Backend.db import db_cursor

#: Sources that are someone saying something, rather than the matter's papers.
#: What comes from them waits for a lawyer to say it belongs to the case.
REVIEW_ORIGINS: frozenset[str] = frozenset({"draft", "research", "hearing", "note"})
_STATED = ("user_provided", "user_confirmed")


def _held_on_matter_row(cur, matter: Resource, f: fields.Field) -> str | None:
    """The comparable form of what the matter row itself says for this field."""
    if f.column is None:
        return None
    cur.execute(f"SELECT {f.column} AS v FROM workspace_matters WHERE id = %s", [matter.id])
    held = (cur.fetchone() or {}).get("v")
    if held in (None, ""):
        return None
    try:
        return fields.normalise(f.type, held)[1]
    except fields.FieldError:
        return None


def _consider(cur, matter: Resource, cand: Candidate) -> dict[str, Any]:
    f = fields.get(cand.field_key, label=cand.label, value_type=cand.value_type)
    text, norm = fields.normalise(f.type, cand.value)
    cur.execute("SELECT id, fact_uid::text AS fact_uid, value_text, value_norm, status, standing, origin, "
                "document_id, page_number, source_type, source_uid FROM matter_facts "
                "WHERE matter_id = %s AND field_key = %s", [matter.id, f.key])
    every = [dict(r) for r in cur.fetchall()]
    current = [r for r in every if r["standing"] == "current"]
    column_norm = _held_on_matter_row(cur, matter, f)
    if column_norm is not None and not any(r["value_norm"] == column_norm for r in current):
        current.append({"id": 0, "fact_uid": None, "value_norm": column_norm, "status": "user_provided",
                        "standing": "current"})

    def same_source(r: dict) -> bool:
        return (r.get("document_id") == cand.document_id and r.get("source_type") == cand.source_type
                and r.get("source_uid") == cand.source_uid and r.get("origin") == cand.origin
                and (cand.document_id is None or r.get("page_number") == cand.page_number))

    if any(r["value_norm"] == norm and same_source(r) for r in every if r.get("id")):
        return {"field": f, "text": text, "norm": norm, "decision": "skip", "reason": "already_recorded"}
    if any(r["value_norm"] == norm and r["standing"] == "rejected" for r in every):
        return {"field": f, "text": text, "norm": norm, "decision": "skip", "reason": "rejected_before"}

    def same_origin(r: dict) -> bool:
        if cand.document_id is not None:
            return r.get("document_id") == cand.document_id
        return bool(cand.source_uid) and r.get("source_type") == cand.source_type \
            and r.get("source_uid") == cand.source_uid

    if any(r["value_norm"] == norm and r["standing"] != "current" and same_origin(r) for r in every):
        # This document's reading was already weighed and set aside (a lawyer
        # chose another value). Reading the document again is not news. The
        # same value from a *different* source is, and is not skipped here.
        return {"field": f, "text": text, "norm": norm, "decision": "skip", "reason": "settled_before"}
    cur.execute("SELECT 1 FROM matter_proposals WHERE matter_id = %s AND kind = 'fact' AND status = 'pending' "
                "AND payload ->> 'field_key' = %s AND payload ->> 'value_norm' = %s LIMIT 1", [matter.id, f.key, norm])
    if cur.fetchone() is not None:
        return {"field": f, "text": text, "norm": norm, "decision": "skip", "reason": "already_proposed"}

    if not current:
        relation = "new"
    elif any(r["value_norm"] == norm for r in current):
        relation = "corroborates"
    else:
        relation = "adds" if f.many else "conflicts"
    stated = [r for r in current if r["status"] in _STATED and r["value_norm"] != norm]

    if cand.origin in REVIEW_ORIGINS:
        decision = "propose"
    elif relation == "conflicts" and stated:
        # A lawyer said otherwise. Their value stands until they change it.
        decision = "propose"
    else:
        decision = "record"
    return {"field": f, "text": text, "norm": norm, "decision": decision, "relation": relation,
            "against": [r for r in current if r["value_norm"] != norm] if relation == "conflicts" else []}


def _title(f: fields.Field, text: str, relation: str, against: list[dict]) -> str:
    if relation == "conflicts":
        return f"{f.label}: {text} — differs from what is recorded"
    if relation == "corroborates":
        return f"{f.label}: {text} — also stated here"
    return f"{f.label}: {text}"


def submit(matter: Resource, candidates: Sequence[Candidate], *, actor: Principal | None,
           batch_uid: str | None = None) -> dict[str, Any]:
    """Take in what was learned from one input. One transaction: either all of
    it is considered against the same state of the matter, or none is."""
    batch = batch_uid or str(uuid.uuid4())
    recorded, proposed, skipped = [], [], []
    conflicting: set[str] = set()
    affects: set[str] = set()
    actor_id = actor.user_id if actor is not None else None
    with db_cursor(commit=True) as cur:
        facts._lock(cur, matter)
        for cand in candidates:
            try:
                seen = _consider(cur, matter, cand.checked())
            except fields.FieldError as exc:
                skipped.append({"field_key": cand.field_key, "reason": "invalid", "detail": str(exc)})
                continue
            f: fields.Field = seen["field"]
            if seen["decision"] == "skip":
                skipped.append({"field_key": f.key, "reason": seen["reason"]})
                continue
            affects.update(f.affects)
            if seen["decision"] == "propose":
                row = proposals.create(
                    cur, matter, "fact", _title(f, seen["text"], seen["relation"], seen["against"]),
                    {"field_key": f.key, "label": f.label, "value": seen["text"], "value_type": f.type,
                     "value_norm": seen["norm"], "relation": seen["relation"]},
                    origin=cand.origin, affects=f.affects, batch_uid=batch, document_id=cand.document_id,
                    page_number=cand.page_number, quote=cand.quote, source_type=cand.source_type,
                    source_uid=cand.source_uid, source_label=cand.source_label, method=cand.method,
                    model_name=cand.model_name, job_id=cand.job_id, actor_id=actor_id)
                proposed.append({"proposal_uid": row["proposal_uid"], "field_key": f.key,
                                 "relation": seen["relation"]})
                continue
            row, outcome = facts.record_claim(cur, matter, cand, actor=actor)
            if row is None:
                skipped.append({"field_key": f.key, "reason": "already_recorded"})
                continue
            recorded.append({"fact_uid": row["fact_uid"], "field_key": f.key, "relation": outcome})
            if outcome == "conflicts":
                conflicting.add(f.key)
    return {"batch_uid": batch, "recorded": recorded, "proposed": proposed, "skipped": skipped,
            "conflicting": sorted(conflicting), "affects": sorted(affects)}
