from __future__ import annotations

from typing import Any, Literal, Optional

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, UploadFile
from pydantic import Field

from Backend.authz import guard, resources as res
from Backend.casespace import (contradictions, draft_context, entities, facts, fields, hearings, history, links,
                               overview, policy, proposals, records, search, timeline)
from Backend.drafting.drafting_router import DraftRequest
from Backend.security.models import StrictModel

router = APIRouter(prefix="/casespace", tags=["CaseSpace"])


def _installed() -> None:
    """The context tables come from `schema/casespace.sql`. Without them the
    rest of the product works as before, and these routes say what is missing
    rather than failing on a table that is not there."""
    if not facts.available():
        raise HTTPException(status_code=503, detail={
            "code": "casespace_not_installed",
            "message": "CaseSpace is not set up on this deployment yet.",
        })


recorded = APIRouter(dependencies=[Depends(_installed)])

ValueType = Literal["text", "date", "datetime", "time", "number"]


# ---------------------------------------------------------------------------
# Where a matter's content may be processed
# ---------------------------------------------------------------------------

class Processing(StrictModel):
    mode: Literal["policy", "local_only"]


@router.get("/{matter_uid}/processing")
def processing(matter_uid: str):
    """Where this matter's content may be processed, for the caller, now.

    `mode` is the matter's own setting. `external.permitted` is the decision an
    AI task on this matter would get, and `external.reasons` lists everything
    standing in the way when it is false: the matter's classification, its
    setting, the caller's own permissions, what the organisation has approved,
    whether a provider exists at all. Reading and indexing a document
    (`always_local`) never leave this deployment whatever it says.
    """
    return policy.describe(matter_uid)


@router.put("/{matter_uid}/processing")
def set_processing(matter_uid: str, payload: Processing):
    """Mark a matter for local processing only, or return it to the
    organisation's policy. Needs permission to classify the matter."""
    try:
        return policy.set_mode(matter_uid, payload.mode)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))


# ---------------------------------------------------------------------------
# The context: what the matter says, and how each thing is known
# ---------------------------------------------------------------------------

class Source(StrictModel):
    """Where the lawyer is reading the value from, if they say."""

    #: One of this matter's documents, with the page and the words if known.
    document_uid: Optional[str] = None
    page: Optional[int] = Field(None, ge=1, le=100_000)
    quote: Optional[str] = Field(None, max_length=2000)
    #: Or a source that is not a document here: "client, by phone, 3 October".
    label: Optional[str] = Field(None, max_length=300)


class ValueIn(StrictModel):
    value: str = Field(..., min_length=1, max_length=4000)
    explanation: Optional[str] = Field(None, max_length=2000)
    source: Optional[Source] = None


class CustomFieldIn(ValueIn):
    #: What the field is called. Its key is derived from this.
    label: str = Field(..., min_length=1, max_length=120)
    value_type: ValueType = "text"


class Explain(StrictModel):
    explanation: Optional[str] = Field(None, max_length=2000)


class Resolve(StrictModel):
    action: Literal["choose", "keep_all", "dismiss"]
    #: For `choose`: the value that stands.
    fact_uid: Optional[str] = None
    explanation: Optional[str] = Field(None, max_length=2000)


def _source(source: Source | None) -> dict[str, Any] | None:
    return source.model_dump(exclude_none=True) if source is not None else None


@router.get("/fields")
def field_catalogue():
    """The fields Madhav understands, in the groups and order a form shows them.
    None is required. A lawyer can add their own (`POST .../context`)."""
    return {"groups": fields.catalogue(), "value_types": list(fields.VALUE_TYPES)}


@recorded.get("/{matter_uid}/context")
def context(matter_uid: str):
    """Everything recorded about the matter.

    Each field carries its `state` (`known`, `conflicting`), the `value` the
    matter gives for it (null while its sources disagree), every current value
    with its source and how it is known, how many sources agree, and how the
    last conflict was settled. `unknown` lists the fields with nothing recorded.
    """
    return facts.context(matter_uid)


@recorded.post("/{matter_uid}/context", status_code=201)
def add_custom_field(matter_uid: str, payload: CustomFieldIn):
    """Record something the registry has no field for. The lawyer names it."""
    key = fields.custom_key(payload.label)
    return facts.set_value(matter_uid, key, payload.value, explanation=payload.explanation,
                           source=_source(payload.source), label=payload.label, value_type=payload.value_type)


@recorded.get("/{matter_uid}/context/{field_key}")
def field(matter_uid: str, field_key: str):
    return facts.field_view(matter_uid, field_key)


@recorded.put("/{matter_uid}/context/{field_key}")
def set_field(matter_uid: str, field_key: str, payload: ValueIn):
    """State the value. It becomes what the matter says: differing values are
    marked outdated and stay in the field's history. Stating a value a source
    already gives confirms that source's row instead of repeating it."""
    return facts.set_value(matter_uid, field_key, payload.value, explanation=payload.explanation,
                           source=_source(payload.source))


@recorded.post("/{matter_uid}/context/{field_key}/values", status_code=201)
def add_field_value(matter_uid: str, field_key: str, payload: ValueIn):
    """Record another source's value beside the others, without deciding
    between them. If it differs, the field is now conflicting."""
    return facts.add_value(matter_uid, field_key, payload.value, explanation=payload.explanation,
                           source=_source(payload.source))


@recorded.get("/{matter_uid}/context/{field_key}/history")
def field_history(matter_uid: str, field_key: str):
    """Every value the field has had, newest first, with who and when, and how
    each conflict was settled."""
    return facts.history(matter_uid, field_key)


@recorded.post("/{matter_uid}/context/{field_key}/resolve")
def resolve_field(matter_uid: str, field_key: str, payload: Resolve):
    """Settle a field whose sources disagree: `choose` one value, `keep_all`
    side by side, or `dismiss` with an explanation."""
    return facts.resolve(matter_uid, field_key, payload.action, fact_uid=payload.fact_uid,
                         explanation=payload.explanation)


@recorded.post("/{matter_uid}/facts/{fact_uid}/confirm")
def confirm_fact(matter_uid: str, fact_uid: str):
    """This value has been checked against its source and is right."""
    return facts.confirm(matter_uid, fact_uid)


@recorded.post("/{matter_uid}/facts/{fact_uid}/reject")
def reject_fact(matter_uid: str, fact_uid: str, payload: Explain | None = None):
    """This value is wrong. It leaves the context, stays in the history, and
    the same reading is not offered again."""
    return facts.reject(matter_uid, fact_uid, explanation=payload.explanation if payload else None)


@recorded.post("/{matter_uid}/facts/{fact_uid}/outdated")
def outdate_fact(matter_uid: str, fact_uid: str, payload: Explain | None = None):
    """This value was right once and is not now."""
    return facts.mark_outdated(matter_uid, fact_uid, explanation=payload.explanation if payload else None)


# ---------------------------------------------------------------------------
# The review queue
# ---------------------------------------------------------------------------

class Accept(StrictModel):
    #: Corrections made before accepting, by payload key (see `editable`).
    edits: Optional[dict[str, Any]] = None
    note: Optional[str] = Field(None, max_length=2000)


class Reject(StrictModel):
    note: Optional[str] = Field(None, max_length=2000)


class BatchDecision(StrictModel):
    decision: Literal["accept", "reject"]


@recorded.get("/{matter_uid}/proposals")
def list_proposals(matter_uid: str,
                   status: Literal["pending", "accepted", "rejected", "superseded", "all"] = "pending",
                   kind: str | None = None,
                   limit: int = Query(50, ge=1, le=100), offset: int = Query(0, ge=0)):
    """What Madhav worked out that is waiting for a lawyer (or, with `status`,
    what was decided). Each names its source and what accepting it would touch.
    `pending` is the count still waiting, by kind, whatever the filter."""
    return proposals.listing(matter_uid, status=status, kind=kind, limit=limit, offset=offset)


@recorded.get("/{matter_uid}/proposals/{proposal_uid}")
def get_proposal(matter_uid: str, proposal_uid: str):
    return proposals.get(matter_uid, proposal_uid)


@recorded.post("/{matter_uid}/proposals/{proposal_uid}/accept")
def accept_proposal(matter_uid: str, proposal_uid: str, payload: Accept | None = None):
    """Record it, as proposed or as corrected. Nothing a proposal describes is
    part of the matter until this."""
    return proposals.accept(matter_uid, proposal_uid, edits=payload.edits if payload else None,
                            note=payload.note if payload else None)


@recorded.post("/{matter_uid}/proposals/{proposal_uid}/reject")
def reject_proposal(matter_uid: str, proposal_uid: str, payload: Reject | None = None):
    """Do not record it, and do not offer the same thing again."""
    return proposals.reject(matter_uid, proposal_uid, note=payload.note if payload else None)


@recorded.post("/{matter_uid}/proposals/batch/{batch_uid}")
def decide_batch(matter_uid: str, batch_uid: str, payload: BatchDecision):
    """Decide everything still pending from one input (one document, one note)."""
    return proposals.decide_batch(matter_uid, batch_uid, payload.decision)


# ---------------------------------------------------------------------------
# Overview, timeline, search
# ---------------------------------------------------------------------------

@recorded.get("/{matter_uid}/overview")
def matter_overview(matter_uid: str):
    """The matter at a glance: the next and last hearing, what needs attention
    (as sentences, most pressing first), what is recent. Counts are of things
    the caller could open; nothing is scored."""
    return overview.overview(matter_uid)


@recorded.get("/{matter_uid}/timeline")
def matter_timeline(matter_uid: str, start: str | None = None, end: str | None = None,
                    types: str | None = Query(None, description="Comma-separated: event, hearing, order, detail, "
                                                                "deadline, task")):
    """One chronology from everything that has a date. Each entry says what it
    is and how it is known; a dated detail whose sources disagree appears once
    for each value, marked `conflicting`."""
    asked = [t.strip() for t in (types or "").split(",") if t.strip()] or None
    bad = [t for t in (asked or []) if t not in timeline.ENTRY_TYPES]
    if bad:
        raise HTTPException(status_code=422, detail=f"Unknown timeline type '{bad[0]}'.")
    return timeline.view(matter_uid, start=start, end=end, types=asked)


@recorded.get("/{matter_uid}/search")
def matter_search(matter_uid: str, q: str = Query(..., min_length=2, max_length=300),
                  types: str | None = Query(None, description="Comma-separated: document, detail, person, record, "
                                                              "draft, task, note, research"),
                  semantic: bool = True, limit: int = Query(20, ge=1, le=50)):
    """Search within this matter. `exact` are places the words are; `semantic`
    are passages close in meaning, which may not contain them. The two are
    never mixed. `not_searched` says where it could not look, and why."""
    asked = [t.strip() for t in (types or "").split(",") if t.strip()] or None
    return search.search(matter_uid, q, types=asked, semantic=semantic, limit=limit)


# ---------------------------------------------------------------------------
# Records: hearings, orders, events, issues, contradictions, gaps, authorities,
# arguments, evidence
# ---------------------------------------------------------------------------

RecordKind = Literal["hearing", "order", "timeline_event", "issue", "contradiction", "gap", "authority", "argument",
                     "evidence"]


class RecordIn(StrictModel):
    kind: RecordKind
    title: str = Field(..., min_length=1, max_length=500)
    body: Optional[str] = Field(None, max_length=20000)
    state: Optional[str] = Field(None, max_length=40)
    #: As the lawyer writes it; kept as written and understood as a date where it is one.
    date: Optional[str] = Field(None, max_length=60)
    data: Optional[dict[str, Any]] = None
    source: Optional[Source] = None


class RecordPatch(StrictModel):
    title: Optional[str] = Field(None, min_length=1, max_length=500)
    body: Optional[str] = Field(None, max_length=20000)
    state: Optional[str] = Field(None, max_length=40)
    date: Optional[str] = Field(None, max_length=60)
    #: Merged key by key; a key sent as null is removed.
    data: Optional[dict[str, Any]] = None
    #: The version this change was made from. A stale one is refused (409).
    base_version: Optional[int] = Field(None, ge=1)
    note: Optional[str] = Field(None, max_length=500)


@recorded.get("/kinds")
def record_kinds():
    """The kinds of record a matter has, with the states each can be in."""
    return {"kinds": [{"kind": k.name, "label": k.label, "plural": k.plural, "states": list(k.states),
                       "default_state": k.default_state} for k in records.KINDS.values()]}


@recorded.get("/{matter_uid}/records")
def list_records(matter_uid: str, kind: RecordKind | None = None, state: str | None = None,
                 standing: Literal["current", "archived", "rejected", "source_removed", "all"] = "current",
                 q: str | None = Query(None, max_length=200),
                 sort: Literal["date", "updated", "created", "title"] = "date",
                 order: Literal["asc", "desc"] = "desc",
                 limit: int = Query(50, ge=1, le=100), offset: int = Query(0, ge=0)):
    """A page of the matter's records, of one kind or of every kind the caller
    may read. `by_state` counts them by state and `by_kind` by kind, both over
    everything the filters matched rather than over this page."""
    return records.listing(matter_uid, kind=kind, state=state, standing=standing, q=q, sort=sort, order=order,
                           limit=limit, offset=offset)


@recorded.post("/{matter_uid}/records", status_code=201)
def create_record(matter_uid: str, payload: RecordIn):
    return records.create(matter_uid, payload.kind, payload.title, body=payload.body, state=payload.state,
                          date=payload.date, data=payload.data, source=_source(payload.source))


@recorded.get("/{matter_uid}/records/{record_uid}")
def get_record(matter_uid: str, record_uid: str):
    """One record, with everything it is linked to."""
    return records.get(matter_uid, record_uid)


@recorded.patch("/{matter_uid}/records/{record_uid}")
def update_record(matter_uid: str, record_uid: str, payload: RecordPatch):
    """Change a record. What it said before is kept as a version."""
    patch = payload.model_dump(exclude_unset=True, exclude={"base_version", "note"})
    return records.update(matter_uid, record_uid, patch, base_version=payload.base_version, note=payload.note)


@recorded.delete("/{matter_uid}/records/{record_uid}")
def delete_record(matter_uid: str, record_uid: str):
    """Remove a record. Its links go with it; what it was linked to stays.
    `GET .../dependents` says what that is first."""
    return records.delete(matter_uid, record_uid)


@recorded.get("/{matter_uid}/records/{record_uid}/dependents")
def record_dependents(matter_uid: str, record_uid: str):
    return records.dependents(matter_uid, record_uid)


@recorded.post("/{matter_uid}/records/{record_uid}/{action}")
def review_record(matter_uid: str, record_uid: str, action: Literal["confirm", "reject", "archive", "restore"]):
    """`confirm`: checked against its source. `reject`: read wrongly, and not
    to be offered again. `archive` / `restore`: put aside, bring back."""
    return {"confirm": records.confirm, "reject": records.reject, "archive": records.archive,
            "restore": records.restore}[action](matter_uid, record_uid)


@recorded.get("/{matter_uid}/records/{record_uid}/versions")
def record_versions(matter_uid: str, record_uid: str):
    """What the record said at each version, newest first, with who changed it."""
    return records.versions(matter_uid, record_uid)


@recorded.post("/{matter_uid}/records/{record_uid}/versions/{version}/restore")
def restore_record_version(matter_uid: str, record_uid: str, version: int):
    """Put the record back to an earlier version. That is itself a new version."""
    return records.restore_version(matter_uid, record_uid, version)


# -- hearings -----------------------------------------------------------------

class NoteIn(StrictModel):
    text: str = Field(..., min_length=1, max_length=8000)


class TaskIn(StrictModel):
    title: str = Field(..., min_length=1, max_length=300)
    due: Optional[str] = Field(None, max_length=60)


class OutcomeIn(StrictModel):
    outcome: str = Field(..., min_length=1, max_length=4000)
    state: Literal["held", "adjourned"] = "held"
    directions: list[str] = Field(default_factory=list, max_length=30)
    observations: Optional[str] = Field(None, max_length=4000)
    adjournment_reason: Optional[str] = Field(None, max_length=1000)
    next_date: Optional[str] = Field(None, max_length=60)
    tasks: list[TaskIn] = Field(default_factory=list, max_length=20)
    base_version: Optional[int] = Field(None, ge=1)


@recorded.post("/{matter_uid}/hearings/{record_uid}/outcome/preview")
def preview_outcome(matter_uid: str, record_uid: str, payload: NoteIn):
    """Read a lawyer's note of what happened and lay it out for review: the
    outcome, the directions, the next date, tasks. **Saves nothing.**"""
    return hearings.outcome_preview(matter_uid, record_uid, payload.text)


@recorded.post("/{matter_uid}/hearings/{record_uid}/outcome")
def save_outcome(matter_uid: str, record_uid: str, payload: OutcomeIn):
    """Save what happened, as reviewed. The next date becomes the matter's
    next hearing, with a hearing scheduled on it and on the calendar; the tasks
    kept are added to the matter's tasks."""
    return hearings.record_outcome(
        matter_uid, record_uid, outcome=payload.outcome, state=payload.state, directions=payload.directions,
        observations=payload.observations, adjournment_reason=payload.adjournment_reason,
        next_date=payload.next_date, tasks=[t.model_dump() for t in payload.tasks],
        base_version=payload.base_version)


@recorded.get("/{matter_uid}/hearings/{record_uid}/prepare")
def prepare_hearing(matter_uid: str, record_uid: str):
    """What bears on a hearing: what it is for, what came of the last one, what
    is linked to it, and what is still open."""
    return hearings.prepare(matter_uid, record_uid)


# -- contradictions and gaps ----------------------------------------------------

@recorded.get("/{matter_uid}/contradictions")
def list_contradictions(matter_uid: str):
    """Everything to review: potential contradictions between sources, details
    whose sources disagree, and possible gaps. All of it is "potential" until a
    lawyer says otherwise."""
    return contradictions.view(matter_uid)


@recorded.post("/{matter_uid}/contradictions/detect")
def detect_contradictions(matter_uid: str):
    """Look again, now. By comparison alone: no model decides what conflicts.
    Each finding is recorded once, however often this runs."""
    return contradictions.run(matter_uid)


# ---------------------------------------------------------------------------
# People and entities
# ---------------------------------------------------------------------------

EntityKind = Literal["person", "organization", "public_body", "place"]


class EntityIn(StrictModel):
    name: str = Field(..., min_length=2, max_length=300)
    kind: EntityKind = "person"
    roles: list[str] = Field(default_factory=list, max_length=12)
    aliases: list[str] = Field(default_factory=list, max_length=20)
    contact: Optional[dict[str, str]] = None
    identifiers: Optional[dict[str, str]] = None
    notes: Optional[str] = Field(None, max_length=8000)


class EntityPatch(StrictModel):
    name: Optional[str] = Field(None, min_length=2, max_length=300)
    kind: Optional[EntityKind] = None
    roles: Optional[list[str]] = Field(None, max_length=12)
    aliases: Optional[list[str]] = Field(None, max_length=20)
    contact: Optional[dict[str, str]] = None
    identifiers: Optional[dict[str, str]] = None
    notes: Optional[str] = Field(None, max_length=8000)


class Merge(StrictModel):
    #: The row that is the same person as this one. Its roles, spellings and links move here.
    other: str


@recorded.get("/roles")
def entity_roles():
    return {"roles": list(entities.ROLES), "kinds": list(entities.KINDS)}


@recorded.get("/{matter_uid}/entities")
def list_entities(matter_uid: str, role: str | None = None, kind: EntityKind | None = None,
                  q: str | None = Query(None, max_length=200),
                  standing: Literal["current", "archived", "merged", "rejected", "all"] = "current",
                  limit: int = Query(100, ge=1, le=200), offset: int = Query(0, ge=0)):
    """The people and bodies in this matter. `possible_duplicates` on a row
    points out others that may be the same person; nothing is merged for you."""
    return entities.listing(matter_uid, role=role, kind=kind, q=q, standing=standing, limit=limit, offset=offset)


@recorded.post("/{matter_uid}/entities", status_code=201)
def create_entity(matter_uid: str, payload: EntityIn):
    return entities.create(matter_uid, payload.name, kind=payload.kind, roles=payload.roles, aliases=payload.aliases,
                           contact=payload.contact, identifiers=payload.identifiers, notes=payload.notes)


@recorded.get("/{matter_uid}/entities/{entity_uid}")
def get_entity(matter_uid: str, entity_uid: str):
    """One person, with everything they are linked to."""
    return entities.get(matter_uid, entity_uid)


@recorded.patch("/{matter_uid}/entities/{entity_uid}")
def update_entity(matter_uid: str, entity_uid: str, payload: EntityPatch):
    return entities.update(matter_uid, entity_uid, payload.model_dump(exclude_unset=True))


@recorded.post("/{matter_uid}/entities/{entity_uid}/merge")
def merge_entity(matter_uid: str, entity_uid: str, payload: Merge):
    """These two rows are one person. Reversible with `unmerge` on the other row."""
    return entities.merge(matter_uid, entity_uid, payload.other)


@recorded.post("/{matter_uid}/entities/{entity_uid}/{action}")
def review_entity(matter_uid: str, entity_uid: str,
                  action: Literal["confirm", "reject", "archive", "restore", "unmerge"]):
    return {"confirm": entities.confirm, "reject": entities.reject, "archive": entities.archive,
            "restore": entities.restore, "unmerge": entities.unmerge}[action](matter_uid, entity_uid)


# ---------------------------------------------------------------------------
# Links and the case map
# ---------------------------------------------------------------------------

LinkType = Literal["record", "entity", "document", "artifact", "event", "session", "task", "note", "field", "case"]


class End(StrictModel):
    type: LinkType
    uid: str = Field(..., min_length=1, max_length=120)


class LinkIn(StrictModel):
    source: End
    target: End
    relation: str = Field("related", max_length=40)
    note: Optional[str] = Field(None, max_length=1000)


@recorded.get("/relations")
def link_vocabulary():
    return {"relations": list(links.RELATIONS), "types": links.TYPES}


@recorded.get("/{matter_uid}/links")
def list_links(matter_uid: str, type: LinkType, uid: str):
    """Everything linked to one thing, in either direction, that the caller may see."""
    return links.listing(matter_uid, type, uid)


@recorded.post("/{matter_uid}/links", status_code=201)
def create_link(matter_uid: str, payload: LinkIn):
    """Link two things in this matter. Both must be in it (a judgment in the
    public corpus is the one exception), and the caller must be able to see both."""
    return links.create(matter_uid, payload.source.type, payload.source.uid, payload.target.type,
                        payload.target.uid, payload.relation, note=payload.note)


@recorded.delete("/{matter_uid}/links/{link_uid}")
def delete_link(matter_uid: str, link_uid: str):
    return links.remove(matter_uid, link_uid)


@recorded.get("/{matter_uid}/map")
def case_map(matter_uid: str, type: LinkType, uid: str, depth: int = Query(2, ge=1, le=4)):
    """The case map around one thing: what it is linked to, and what those are
    linked to. Nodes and edges, only of what the caller may see."""
    return links.graph(matter_uid, type, uid, depth=depth)


# ---------------------------------------------------------------------------
# Drafting in this matter
# ---------------------------------------------------------------------------
#
# Generation itself is the drafting routes (`POST /drafting/generate[/stream]`
# with `matter_uid`): the same drafting, given this matter's context. What is
# here is what only a matter has: what it already knows for a kind of
# document, and what each of its drafts was built on.

class ReadinessIn(StrictModel):
    draft_type: str = Field(..., min_length=1, max_length=120)


class DuplicateIn(StrictModel):
    title: Optional[str] = Field(None, max_length=300)


@recorded.post("/{matter_uid}/drafting/readiness")
def drafting_readiness(matter_uid: str, payload: ReadinessIn):
    """What Madhav already has for this kind of document, and what it would
    have to ask: `known` (each with its source), `missing` (each a question),
    `conflicting`, `awaiting_review`, and a `summary` sentence. Nothing is
    generated and nothing is sent to a model."""
    return draft_context.readiness(matter_uid, payload.draft_type)


@recorded.get("/{matter_uid}/drafts")
def matter_drafts(matter_uid: str, limit: int = Query(50, ge=1, le=100), offset: int = Query(0, ge=0)):
    """The matter's drafts. `context.stale` is true when a recorded detail the
    draft was built on has changed since; `context.changed` names which."""
    return draft_context.drafts(matter_uid, limit=limit, offset=offset)


@recorded.get("/{matter_uid}/drafts/{artifact_uid}/context")
def draft_built_on(matter_uid: str, artifact_uid: str):
    """What one draft was given about its matter, and what has changed since.
    The draft is never rewritten because of it."""
    return draft_context.built_on(matter_uid, artifact_uid)


@recorded.post("/{matter_uid}/drafts/{artifact_uid}/duplicate", status_code=201)
def duplicate_draft(matter_uid: str, artifact_uid: str, payload: DuplicateIn | None = None):
    """A copy of a draft in the same matter, to work on separately."""
    return draft_context.duplicate(matter_uid, artifact_uid, title=payload.title if payload else None)


@recorded.get("/{matter_uid}/drafts/{artifact_uid}/compare")
def compare_draft(matter_uid: str, artifact_uid: str, version: str = Query(..., max_length=80),
                  against: str | None = Query(None, max_length=80)):
    """What changed between an earlier version of a draft (`version`, from
    `GET /artifacts/{uid}/versions`) and the current text, or another version."""
    return draft_context.compare(matter_uid, artifact_uid, version, against=against)


@recorded.delete("/{matter_uid}/drafts/{artifact_uid}")
def delete_draft(matter_uid: str, artifact_uid: str):
    """Delete a draft. Hidden at once, restorable until `purge_after`
    (Settings → Data retention). Refused under a legal hold (409)."""
    scheduled = draft_context.delete(matter_uid, artifact_uid)
    return {"deleted": True, "artifact_uid": artifact_uid, "scheduled": True,
            "purge_after": scheduled["purge_after"], "held": scheduled["held"],
            "request_uid": scheduled["request_uid"], "note": scheduled["note"]}


# -- One of this matter's drafts, through its matter ---------------------------
#
# Opening, saving, renaming, versions, export, refining, reviewing and checking
# a draft of this matter, and generating one. Each route first confirms the
# draft is this matter's (`draft_context.in_matter`: not found otherwise, for a
# draft of another matter, of none, of another firm, or one the reader cannot
# see), then hands over to the general artifact or drafting route. So there is
# one copy of every check and of every response, and the general routes, which
# the Drafting Studio uses, are unchanged. A refine or review also carries the
# matter into its job, which checks it again when it runs.

class MatterDraftPatch(StrictModel):
    title: Optional[str] = Field(None, min_length=1, max_length=500)
    content: Optional[str] = None
    #: The `content_version` the editor last had: a save against an older one is a 409 `edit_conflict`.
    base_version: Optional[str] = Field(None, max_length=80)


class MatterDraftRevert(StrictModel):
    version_id: str = Field(..., min_length=1, max_length=80)


class MatterDraftRefine(StrictModel):
    instruction: str = Field(..., min_length=1, max_length=20000)


class MatterDraftAnalyze(StrictModel):
    draft_type: Optional[str] = Field(None, max_length=120)


@recorded.get("/{matter_uid}/drafts/{artifact_uid}")
def matter_draft(matter_uid: str, artifact_uid: str):
    """The draft, as `GET /artifacts/{uid}` gives it (with `content_version` and `matter_uid`)."""
    from Backend.artifacts import router as artifacts

    draft_context.in_matter(matter_uid, artifact_uid)
    return artifacts.get(artifact_uid)


@recorded.patch("/{matter_uid}/drafts/{artifact_uid}")
def save_matter_draft(matter_uid: str, artifact_uid: str, payload: MatterDraftPatch):
    """Save the text (with `base_version`, a save over someone else's newer
    text is a 409 `edit_conflict`), rename it, or both."""
    from Backend.artifacts import router as artifacts

    draft_context.in_matter(matter_uid, artifact_uid)
    return artifacts.patch(artifact_uid, artifacts.ArtifactPatch(
        title=payload.title, content=payload.content, base_version=payload.base_version))


@recorded.get("/{matter_uid}/drafts/{artifact_uid}/versions")
def matter_draft_versions(matter_uid: str, artifact_uid: str):
    """Its earlier versions, newest first, without their text."""
    from Backend.artifacts import router as artifacts

    draft_context.in_matter(matter_uid, artifact_uid)
    return artifacts.versions(artifact_uid)


@recorded.post("/{matter_uid}/drafts/{artifact_uid}/revert")
def revert_matter_draft(matter_uid: str, artifact_uid: str, payload: MatterDraftRevert):
    """Put an earlier version back. The text it replaces is kept as a version too."""
    from Backend.artifacts import router as artifacts

    draft_context.in_matter(matter_uid, artifact_uid)
    return artifacts.revert(artifact_uid, artifacts.ArtifactRevert(version_id=payload.version_id))


@recorded.post("/{matter_uid}/drafts/import-docx")
async def import_matter_docx(
    matter_uid: str,
    file: UploadFile = File(...),
    title: Optional[str] = Form(None),
    accept_tracked: bool = Form(False),
):
    """Open a Word file as a draft of this matter.

    The same importer the studio uses, given the matter — so a lawyer's
    existing work comes into the CaseSpace it belongs to rather than into a
    standalone draft they then have to move.
    """
    from Backend.artifacts import router as artifacts

    # The matter's own permission to create a draft in it, checked the way
    # every other creation here is.
    guard.create_in("artifact", matter_uid, feature="drafting")
    return await artifacts.import_docx_file(
        file=file, title=title, matter_uid=matter_uid, accept_tracked=accept_tracked
    )


@recorded.get("/{matter_uid}/drafts/{artifact_uid}/format")
def matter_draft_format(matter_uid: str, artifact_uid: str):
    """How this matter's draft must be presented. One copy of every check."""
    from Backend.artifacts import router as artifacts

    draft_context.in_matter(matter_uid, artifact_uid)
    return artifacts.document_format(artifact_uid)


@recorded.put("/{matter_uid}/drafts/{artifact_uid}/format")
def set_matter_draft_format(matter_uid: str, artifact_uid: str, payload: dict):
    """Change this matter's draft page: margins, paper, orientation."""
    from Backend.artifacts import router as artifacts

    draft_context.in_matter(matter_uid, artifact_uid)
    return artifacts.set_document_format(artifact_uid, artifacts.FormatOverrides(**payload))


@recorded.get("/{matter_uid}/drafts/{artifact_uid}/authorities")
def matter_draft_authorities(matter_uid: str, artifact_uid: str):
    """What this matter's draft cites, and where."""
    from Backend.artifacts import router as artifacts

    draft_context.in_matter(matter_uid, artifact_uid)
    return artifacts.authorities(artifact_uid)


@recorded.get("/{matter_uid}/drafts/{artifact_uid}/export/{fmt}")
def export_matter_draft(matter_uid: str, artifact_uid: str, fmt: str, fidelity: str = "auto"):
    """The draft as `docx`, `md` or `txt`. Export is its own permission, and audited.

    `fidelity=original` patches the Word file the draft was imported from, so a
    matter's draft keeps its original formatting exactly as a studio draft does.
    """
    from Backend.artifacts import router as artifacts

    draft_context.in_matter(matter_uid, artifact_uid)
    return artifacts.export(artifact_uid, fmt, fidelity)


@recorded.post("/{matter_uid}/drafts/{artifact_uid}/export-pdf")
def export_matter_draft_pdf(matter_uid: str, artifact_uid: str, request: Request):
    """The draft as a PDF, or a JSON `fallback` when PDF rendering is not
    available on this deployment (print from the browser instead)."""
    from Backend.drafting import drafting_router as dr

    draft_context.in_matter(matter_uid, artifact_uid)
    return dr.export_pdf(dr.ExportPdfRequest(artifact_uid=artifact_uid), request)


@recorded.post("/{matter_uid}/drafts/{artifact_uid}/refine/stream")
def refine_matter_draft(matter_uid: str, artifact_uid: str, payload: MatterDraftRefine, request: Request):
    """Ask Madhav to change the draft, streamed as a job, given what the matter
    records (`matter_context` in the `done` frame). Tokens are provisional; Stop
    is `POST /jobs/{id}/cancel` and leaves the draft as it was."""
    from Backend.drafting import drafting_router as dr

    draft_context.in_matter(matter_uid, artifact_uid)
    return dr.refine_draft_stream(dr.RefineRequest(artifact_uid=artifact_uid, instruction=payload.instruction,
                                                   draft_of_matter=matter_uid), request)


@recorded.post("/{matter_uid}/drafts/{artifact_uid}/review/stream")
def review_matter_draft(matter_uid: str, artifact_uid: str, request: Request):
    """Madhav's review of the saved text, streamed as a job."""
    from Backend.drafting import drafting_router as dr

    draft_context.in_matter(matter_uid, artifact_uid)
    return dr.review_draft_stream(dr.ReviewRequest(artifact_uid=artifact_uid, draft_of_matter=matter_uid), request)


@recorded.post("/{matter_uid}/drafts/{artifact_uid}/analyze")
def analyze_matter_draft(matter_uid: str, artifact_uid: str, payload: MatterDraftAnalyze | None = None):
    """The rule checks on the saved text, and any review already on record. No model runs."""
    from Backend.drafting import drafting_router as dr

    draft_context.in_matter(matter_uid, artifact_uid)
    return dr.analyze(dr.AnalyzeRequest(artifact_uid=artifact_uid,
                                        draft_type=payload.draft_type if payload else None))


def _for_this_matter(matter_uid: str, payload):
    """A generation request for this matter. Naming another one is refused."""
    if payload.matter_uid and payload.matter_uid != matter_uid:
        raise HTTPException(status_code=422, detail={
            "code": "invalid", "message": "This request names a different matter from the one it was sent to."})
    matter = guard.require("matter.view", res.matter(matter_uid))
    return payload.model_copy(update={"matter_uid": matter.uid})


@recorded.post("/{matter_uid}/drafting/generate")
def generate_matter_draft(matter_uid: str, payload: DraftRequest, request: Request):
    """Generate a draft in this matter, in one call: `POST /drafting/generate`
    with this matter. The response adds `matter_context` and `context_updates`."""
    from Backend.drafting import drafting_router as dr

    return dr.generate_draft(_for_this_matter(matter_uid, payload), request)


@recorded.post("/{matter_uid}/drafting/generate/stream")
def generate_matter_draft_stream(matter_uid: str, payload: DraftRequest, request: Request):
    """The same, streamed as a job."""
    from Backend.drafting import drafting_router as dr

    return dr.generate_draft_stream(_for_this_matter(matter_uid, payload), request)


# ---------------------------------------------------------------------------
# Case History
# ---------------------------------------------------------------------------

@recorded.get("/{matter_uid}/history")
def case_history(matter_uid: str, limit: int = Query(50, ge=1, le=100), before: int | None = Query(None, ge=1),
                 kind: str | None = None):
    """What happened in this matter, newest first: who, what, when. It names
    what changed and never repeats the content. `before` is `next_before` from
    the previous page."""
    return history.listing(matter_uid, limit=limit, before=before, kind=kind)


router.include_router(recorded)
