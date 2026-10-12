"""The review queue: what Madhav worked out, waiting for a lawyer.

    create(cur, matter, kind, title, payload, ...)   put something in the queue
    listing(matter_uid, status=..., kind=...)        what is waiting, or decided
    accept(matter_uid, proposal_uid, edits=...)      record it, as given or as corrected
    reject(matter_uid, proposal_uid, note=...)       do not, and do not offer it again
    decide_batch(matter_uid, batch_uid, decision)    everything from one input at once

A proposal is the only way something a model produced can change what a matter
already says, and the only way something said in passing — in a drafting
instruction, a hearing note — becomes part of the matter. It carries its source,
says which parts of the matter accepting it would touch, and does nothing until
a person decides.

Each kind registers how it is accepted and rejected (`register`). Accepting runs
on one cursor with the decision, so a proposal is never marked accepted without
its effect, or the reverse. A lawyer may correct it first (`edits`); what was
proposed and what was recorded are then both on the row.

A proposal read from a document is shown only to someone who may read that
document, like the facts it would become.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

from Backend.authz import audit as authz_audit, guard, resources as res
from Backend.authz.principal import Principal
from Backend.authz.resources import Resource
from Backend.casespace import facts, fields, scope as cs_scope
from Backend.casespace.facts import Candidate, ContextError
from Backend.db import as_jsonb, db_cursor, fetch_all, fetch_one, to_jsonable

STATUSES: tuple[str, ...] = ("pending", "accepted", "rejected", "superseded")
EVENT = "MATTER_PROPOSAL_DECIDED"


@dataclass(frozen=True)
class Kind:
    name: str
    #: What it is called in a list: "A value for a field".
    label: str
    #: The matter section whose view / edit permission governs it.
    section: str
    #: (cur, matter, proposal row, payload as decided, actor) -> what it created.
    accept: Callable[[Any, Resource, dict, dict, Principal], dict]
    #: Optional: what rejecting it records (so the same thing is not offered again).
    reject: Callable[[Any, Resource, dict, Principal], dict | None] | None = None
    #: Payload keys a lawyer may change before accepting.
    editable: tuple[str, ...] = ()


_KINDS: dict[str, Kind] = {}


def register(kind: Kind) -> Kind:
    _KINDS[kind.name] = kind
    return kind


def kinds() -> tuple[str, ...]:
    return tuple(_KINDS)


def _kind(name: str) -> Kind:
    try:
        return _KINDS[name]
    except KeyError:
        raise ContextError("unknown_kind", f"Nothing here knows how to decide a '{name}' proposal.") from None


_COLS = ("p.id, p.proposal_uid::text AS proposal_uid, p.matter_id, p.kind, p.title, p.payload, p.affects, "
         "p.batch_uid::text AS batch_uid, p.origin, p.document_id, p.page_number, p.quote, p.source_type, "
         "p.source_uid, p.source_label, p.method, p.model_name, p.status, p.decided_at, p.decision_note, p.edited, "
         "p.result, p.created_at, du.full_name AS decided_by")
_FROM = "FROM matter_proposals p LEFT JOIN app_users du ON du.id = p.decided_by_user_id"


# ---------------------------------------------------------------------------
# Creating
# ---------------------------------------------------------------------------

def create(cur, matter: Resource, kind: str, title: str, payload: dict[str, Any], *, origin: str,
           affects: tuple[str, ...] | list[str] = (), batch_uid: str | None = None, document_id: int | None = None,
           page_number: int | None = None, quote: str | None = None, source_type: str | None = None,
           source_uid: str | None = None, source_label: str | None = None, method: str = "model",
           model_name: str | None = None, job_id: int | None = None, actor_id: int | None = None) -> dict:
    _kind(kind)
    cur.execute(
        """
        INSERT INTO matter_proposals (organization_id, matter_id, kind, title, payload, affects, batch_uid, origin,
                                      document_id, page_number, quote, source_type, source_uid, source_label,
                                      method, model_name, job_id, created_by_user_id)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        RETURNING id, proposal_uid::text AS proposal_uid, kind, title, status
        """,
        [matter.org_id, matter.id, kind, title[:300], as_jsonb(payload), list(affects), batch_uid, origin,
         document_id, page_number, (quote or None) and quote[:2000], source_type, source_uid,
         (source_label or None) and source_label[:300], method, model_name, job_id, actor_id],
    )
    return dict(cur.fetchone())


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------

def _view(row: dict, docs: dict[int, dict]) -> dict[str, Any]:
    if row.get("document_id") is not None:
        doc = docs.get(int(row["document_id"]), {})
        source = {"kind": "document", "document_uid": doc.get("document_uid"), "title": doc.get("title"),
                  "document_type": doc.get("document_type"), "page": row.get("page_number"), "quote": row.get("quote")}
    else:
        source = {"kind": row.get("source_type") or row["origin"], "uid": row.get("source_uid"),
                  "label": row.get("source_label"), "quote": row.get("quote")}
    kind = _KINDS.get(row["kind"])
    return to_jsonable({
        "proposal_uid": row["proposal_uid"], "kind": row["kind"], "kind_label": kind.label if kind else row["kind"],
        "title": row["title"], "payload": row.get("payload") or {}, "affects": list(row.get("affects") or []),
        "editable": list(kind.editable) if kind else [],
        "batch_uid": row.get("batch_uid"), "origin": row["origin"], "method": row["method"], "source": source,
        "status": row["status"], "decided_at": row.get("decided_at"), "decided_by": row.get("decided_by"),
        "decision_note": row.get("decision_note"), "edited": bool(row.get("edited")), "result": row.get("result"),
        "created_at": row.get("created_at"),
    })


def _readable(rows: list[dict], matter: Resource, who: Principal) -> tuple[list[dict], dict[int, dict]]:
    """Only the kinds this person may see, and nothing read from a document
    they may not read."""
    allowed: dict[str, bool] = {}
    kept = []
    for r in rows:
        kind = _KINDS.get(r["kind"])
        if kind is None:
            continue
        if kind.section not in allowed:
            allowed[kind.section] = guard.check("section.view", res.section(matter, kind.section), who=who).allowed
        if allowed[kind.section]:
            kept.append(r)
    ids = sorted({int(r["document_id"]) for r in kept if r.get("document_id") is not None})
    docs = cs_scope.visible_documents(matter, who, ids) if ids else {}
    return [r for r in kept if r.get("document_id") is None or int(r["document_id"]) in docs], docs


def listing(matter_uid: str, *, status: str = "pending", kind: str | None = None, limit: int = 50,
            offset: int = 0, who: Principal | None = None) -> dict[str, Any]:
    p = who or guard.principal()
    matter = guard.require("matter.view", res.matter(matter_uid), who=p)
    if status not in (*STATUSES, "all"):
        raise fields.FieldError("Unknown status.")
    where, params = "p.matter_id = %s", [matter.id]
    if status != "all":
        where += " AND p.status = %s"
        params.append(status)
    if kind:
        where += " AND p.kind = %s"
        params.append(kind)
    # Visibility is decided per row (its kind, its source document), so the page
    # is cut after filtering: a count must not include what the reader cannot see.
    rows, docs = _readable(fetch_all(f"SELECT {_COLS} {_FROM} WHERE {where} ORDER BY p.id DESC LIMIT 2000", params),
                           matter, p)
    page = rows[offset:offset + limit]
    pending, _ = _readable(fetch_all(f"SELECT {_COLS} {_FROM} WHERE p.matter_id = %s AND p.status = 'pending' "
                                     "ORDER BY p.id DESC LIMIT 2000", [matter.id]), matter, p) \
        if status != "pending" or kind else (rows, docs)
    by_kind: dict[str, int] = {}
    for r in pending:
        by_kind[r["kind"]] = by_kind.get(r["kind"], 0) + 1
    return {"results": [_view(r, docs) for r in page], "total": len(rows),
            "has_more": offset + len(page) < len(rows),
            "pending": {"total": len(pending), "by_kind": by_kind}}


def _load(matter: Resource, proposal_uid: str, who: Principal) -> tuple[dict, dict[int, dict]]:
    row = fetch_one(f"SELECT {_COLS} {_FROM} WHERE p.proposal_uid::text = %s AND p.matter_id = %s",
                    [str(proposal_uid), matter.id])
    rows, docs = _readable([row] if row else [], matter, who)
    if not rows:
        raise ContextError("not_found", "That proposal is not on this matter.", status=404)
    return rows[0], docs


def get(matter_uid: str, proposal_uid: str, *, who: Principal | None = None) -> dict[str, Any]:
    p = who or guard.principal()
    matter = guard.require("matter.view", res.matter(matter_uid), who=p)
    row, docs = _load(matter, proposal_uid, p)
    return _view(row, docs)


# ---------------------------------------------------------------------------
# Deciding
# ---------------------------------------------------------------------------

def _decide(cur, matter: Resource, row: dict, kind: Kind, p: Principal, *, accepted: bool,
            edits: dict | None, note: str | None) -> dict:
    cur.execute("SELECT status FROM matter_proposals WHERE id = %s FOR UPDATE", [row["id"]])
    current = (cur.fetchone() or {}).get("status")
    if current != "pending":
        raise ContextError("already_decided", f"This was already {current}.")
    payload = dict(row.get("payload") or {})
    edited = False
    if accepted and edits:
        unknown = sorted(set(edits) - set(kind.editable))
        if unknown:
            raise fields.FieldError(f"'{unknown[0]}' cannot be changed on this kind of proposal.")
        changed = {k: v for k, v in edits.items() if payload.get(k) != v}
        if changed:
            edited = True
            payload = {**payload, **changed, "proposed": {k: payload.get(k) for k in changed}}
    result = kind.accept(cur, matter, row, payload, p) if accepted else (
        kind.reject(cur, matter, row, p) if kind.reject else None)
    cur.execute(
        "UPDATE matter_proposals SET status = %s, decided_by_user_id = %s, decided_at = NOW(), decision_note = %s, "
        "edited = %s, payload = %s, result = %s WHERE id = %s",
        ["accepted" if accepted else "rejected", p.user_id, (note or None) and note[:2000], edited,
         as_jsonb(payload), as_jsonb(result) if result is not None else None, row["id"]])
    authz_audit.change(cur, p, EVENT, organization_id=matter.org_id, resource_type="matter", resource_id=matter.uid,
                       action="proposal.accept" if accepted else "proposal.reject", matter_id=matter.id,
                       feature=res.section(matter, kind.section).feature,
                       metadata={"proposal_uid": row["proposal_uid"], "kind": row["kind"], "edited": edited,
                                 "origin": row["origin"], "affects": list(row.get("affects") or [])})
    return {"proposal_uid": row["proposal_uid"], "status": "accepted" if accepted else "rejected",
            "edited": edited, "result": result}


def _decision(matter_uid: str, proposal_uid: str, *, accepted: bool, edits: dict | None, note: str | None,
              who: Principal | None) -> dict[str, Any]:
    p = who or guard.principal()
    matter = guard.require("matter.view", res.matter(matter_uid), who=p)
    row, _docs = _load(matter, proposal_uid, p)
    kind = _kind(row["kind"])
    guard.require("section.edit", res.section(matter, kind.section), who=p, not_found=False)
    facts._writable(matter)
    with db_cursor(commit=True) as cur:
        facts._lock(cur, matter)
        outcome = _decide(cur, matter, row, kind, p, accepted=accepted, edits=edits, note=note)
    return {**get(matter_uid, proposal_uid, who=p), "outcome": outcome}


def accept(matter_uid: str, proposal_uid: str, *, edits: dict | None = None, note: str | None = None,
           who: Principal | None = None) -> dict[str, Any]:
    return _decision(matter_uid, proposal_uid, accepted=True, edits=edits, note=note, who=who)


def reject(matter_uid: str, proposal_uid: str, *, note: str | None = None,
           who: Principal | None = None) -> dict[str, Any]:
    return _decision(matter_uid, proposal_uid, accepted=False, edits=None, note=note, who=who)


def decide_batch(matter_uid: str, batch_uid: str, decision: str, *, who: Principal | None = None) -> dict[str, Any]:
    """Accept or reject everything still pending from one input. Each is
    authorized for its own kind; one the caller may not decide is left pending
    and counted, never silently skipped."""
    if decision not in ("accept", "reject"):
        raise fields.FieldError("A batch is decided by 'accept' or 'reject'.")
    p = who or guard.principal()
    matter = guard.require("matter.view", res.matter(matter_uid), who=p)
    facts._writable(matter)
    rows, _docs = _readable(fetch_all(
        f"SELECT {_COLS} {_FROM} WHERE p.matter_id = %s AND p.batch_uid::text = %s AND p.status = 'pending' "
        "ORDER BY p.id", [matter.id, str(batch_uid)]), matter, p)
    decided, left = [], 0
    with db_cursor(commit=True) as cur:
        facts._lock(cur, matter)
        for row in rows:
            kind = _kind(row["kind"])
            if not guard.check("section.edit", res.section(matter, kind.section), who=p).allowed:
                left += 1
                continue
            decided.append(_decide(cur, matter, row, kind, p, accepted=decision == "accept", edits=None, note=None))
    return {"decided": decided, "left_pending": left}


def supersede(cur, matter_id: int, *, kind: str, where_payload: dict[str, Any]) -> int:
    """Close pending proposals that no longer apply (the thing they proposed was
    recorded another way)."""
    cur.execute("UPDATE matter_proposals SET status = 'superseded', decided_at = NOW() "
                "WHERE matter_id = %s AND kind = %s AND status = 'pending' AND payload @> %s::jsonb RETURNING id",
                [matter_id, kind, as_jsonb(where_payload)])
    return len(cur.fetchall())


# ---------------------------------------------------------------------------
# kind: a value for a field
# ---------------------------------------------------------------------------

def _fact_candidate(row: dict, payload: dict, *, status: str, edited: bool = False) -> Candidate:
    return Candidate(
        field_key=payload["field_key"], value=payload["value"], status=status, origin=row["origin"],
        # Corrected by the lawyer before accepting: the value is theirs now,
        # and the source is where they were looking when they wrote it.
        method="user" if edited else row["method"], label=payload.get("label"),
        value_type=payload.get("value_type"), document_id=row.get("document_id"),
        page_number=row.get("page_number"), quote=row.get("quote"), source_type=row.get("source_type"),
        source_uid=row.get("source_uid"), source_label=row.get("source_label"), model_name=row.get("model_name"),
        explanation="Corrected when it was accepted." if edited else None)


def _accept_fact(cur, matter: Resource, row: dict, payload: dict, p: Principal) -> dict:
    cand = _fact_candidate(row, payload, status="user_confirmed", edited="proposed" in payload)
    recorded = facts.apply_value(cur, matter, cand, actor=p, action="context.accept")
    return {"fact_uid": recorded["fact_uid"], "field_key": payload["field_key"]}


def _reject_fact(cur, matter: Resource, row: dict, p: Principal) -> dict | None:
    # Kept as a rejected value: the field's history shows it was read and
    # refused, and the same reading is not put to the lawyer twice.
    payload = row.get("payload") or {}
    recorded, _outcome = facts.record_claim(
        cur, matter, _fact_candidate(row, payload, status="extracted" if row["method"] != "user" else "user_provided"),
        actor=p, standing="rejected")
    return {"fact_uid": recorded["fact_uid"], "field_key": payload.get("field_key")} if recorded else None


register(Kind(name="fact", label="A value for a field", section=facts.SECTION, accept=_accept_fact,
              reject=_reject_fact, editable=("value",)))
