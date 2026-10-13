from __future__ import annotations

from typing import Any, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import Field

from Backend.casespace import facts
from Backend.casespace.research import (access, briefs, compare, coverage, deep, export, framing, from_object, home,
                                        items, planning, questions, search, transfer, treatment)
from Backend.casespace.research.web import service as web_service
from Backend.security.models import StrictModel


def _installed() -> None:
    """These routes need `schema/casespace.sql` and `schema/casespace_research.sql`."""
    from Backend.db import table_exists

    if not facts.available() or not table_exists("matter_research_events"):
        raise HTTPException(status_code=503, detail={
            "code": "casespace_research_not_installed",
            "message": "Research inside a matter is not set up on this deployment yet.",
        })


router = APIRouter(prefix="/casespace/{matter_uid}/research", tags=["CaseSpace research"],
                   dependencies=[Depends(_installed)])

QuestionStatus = Literal["open", "researching", "review_needed", "sufficient_for_now", "resolved", "archived"]
Priority = Literal["low", "normal", "high"]
ItemKind = Literal["authority", "passage", "search", "report", "comparison", "note"]
Stance = Literal["supporting", "opposing", "neutral", "unassessed"]
CheckKey = Literal["supreme_court", "contrary", "treatment", "similar", "recent", "high_court", "statute",
                   "amendments", "web"]


class Options(StrictModel):
    """The lawyer's switches on a plan. Everything defaults to on."""

    use_matter_context: bool = True
    use_formulations: bool = True
    use_meaning: bool = True
    year_from: Optional[int] = Field(None, ge=1800, le=2100)
    year_to: Optional[int] = Field(None, ge=1800, le=2100)


def _options(options: Options | None) -> dict[str, Any]:
    return options.model_dump(exclude_none=True) if options is not None else {}


def _run(operation: str, payload: dict[str, Any], request: Request | None) -> dict[str, Any]:
    """Through the one door: admission, the pool, the allowance, the audit."""
    from Backend.orchestration import request_manager as rm
    from Backend.orchestration.contracts import OrchestrationError

    try:
        _handle, outcome = rm.run(operation, payload, idempotency_key=rm.idempotency_key_from(request))
    except OrchestrationError as err:
        headers = {"Retry-After": str(max(1, int(round(err.retry_after_s))))} if err.retry_after_s else None
        data = {k: v for k, v in err.data.items() if k != "http_status"}
        raise HTTPException(status_code=int(err.data.get("http_status", err.spec.http_status)), headers=headers,
                            detail={**data, "code": data.get("code", err.code), "message": err.detail}) from None
    return outcome.get("result") if outcome.get("result") is not None else outcome


# ---------------------------------------------------------------------------
# Home, coverage, the frame, the plan
# ---------------------------------------------------------------------------

@router.get("")
def research_home(matter_uid: str):
    """Where this matter's research stands: what Madhav understands of the
    matter (with sources), its questions, what is worth a look, what is saved.
    `attention` lines are recommendations, never statements about the law."""
    return home.home(matter_uid)


@router.get("/coverage")
def research_coverage(matter_uid: str):
    """What can and cannot be searched on this deployment, and why. The same
    block rides on every research response."""
    access.reader(matter_uid)
    return coverage.build(["supreme_court_judgments"])


@router.get("/frame")
def research_frame(matter_uid: str):
    """What the matter records that shapes a research question: forum, stage,
    provisions, open issues. No document text and no party names."""
    access.reader(matter_uid)
    return framing.frame(matter_uid)


class PlanIn(StrictModel):
    query: str = Field(..., min_length=3, max_length=1000)
    options: Optional[Options] = None


@router.post("/plan")
def research_plan(matter_uid: str, payload: PlanIn):
    """How a question would be researched, before anything is searched: what it
    was understood to ask, the routes, what was assumed, and other ways the
    point is written (generated, and labelled so). By rules; no model."""
    _matter, p = access.reader(matter_uid)
    options = _options(payload.options)
    frame = framing.frame(matter_uid, who=p) if options.get("use_matter_context", True) else None
    return {**planning.plan(payload.query, frame=frame, options=options), "coverage": coverage.build([])}


# ---------------------------------------------------------------------------
# Search and runs
# ---------------------------------------------------------------------------

class SearchIn(StrictModel):
    query: str = Field(..., min_length=3, max_length=1000)
    question_uid: Optional[str] = None
    options: Optional[Options] = None
    limit: int = Field(20, ge=1, le=50)


@router.post("/search")
def research_search(matter_uid: str, payload: SearchIn, request: Request = None):
    """Search the judgment corpus from inside this matter. Returns the plan,
    result cards that each say why they are there, what was and was not
    searched, and the run it was kept as."""
    return _run("casespace.research.search",
                {"matter_uid": matter_uid, "query": payload.query, "question_uid": payload.question_uid,
                 "options": _options(payload.options), "limit": payload.limit}, request)


class PositionIn(StrictModel):
    query: Optional[str] = Field(None, max_length=1000)
    question_uid: Optional[str] = None
    options: Optional[Options] = None


def _position_payload(matter_uid: str, payload: PositionIn) -> dict[str, Any]:
    if not (payload.query or "").strip() and not payload.question_uid:
        raise HTTPException(status_code=422, detail="Ask a question or name a research question.")
    return {"matter_uid": matter_uid, "query": payload.query, "question_uid": payload.question_uid,
            "options": _options(payload.options)}


@router.post("/position")
def research_position(matter_uid: str, payload: PositionIn, request: Request = None):
    """Madhav's draft of a research position from the retrieved judgments:
    every proposition labelled with its source, checked, and reviewed for
    wording that claims too much. A draft, kept as a run. It is not the
    matter's position unless a lawyer adopts it."""
    return _run("casespace.research.position", _position_payload(matter_uid, payload), request)


@router.post("/position/stream")
def research_position_stream(matter_uid: str, payload: PositionIn, request: Request = None):
    """The same, streamed as a job. Tokens are provisional; `done` carries what
    was checked and kept. Stop is `POST /jobs/{job_id}/cancel`."""
    from Backend.orchestration import request_manager as rm

    handle = rm.submit("casespace.research.position", _position_payload(matter_uid, payload),
                       idempotency_key=rm.idempotency_key_from(request))
    return rm.sse_response(rm.stream(handle))


@router.get("/runs")
def research_runs(matter_uid: str, question_uid: str | None = None, kind: str | None = None,
                  limit: int = Query(30, ge=1, le=100), offset: int = Query(0, ge=0)):
    return search.runs(matter_uid, question_uid=question_uid, kind=kind, limit=limit, offset=offset)


@router.get("/runs/{run_uid}")
def research_run(matter_uid: str, run_uid: str, offset: int = Query(0, ge=0), limit: int = Query(20, ge=1, le=50)):
    """A kept run, or a further page of a search. Nothing is searched again:
    the list is as it was ranked then, with what is known about each judgment
    now. `reproducible_from` says what it was made from."""
    return search.page(matter_uid, run_uid, offset=offset, limit=limit)


# ---------------------------------------------------------------------------
# Authorities
# ---------------------------------------------------------------------------

@router.get("/authorities/{case_uid}/brief")
def authority_brief(matter_uid: str, case_uid: str, question: str | None = Query(None, max_length=1000),
                    question_uid: str | None = None, run_uid: str | None = None):
    """One judgment, read for this matter: its identity, the court's own words
    on the question, Madhav's stored analysis of it (labelled, never mixed with
    the court's words), why it may be relevant here, and what to check."""
    return briefs.brief(matter_uid, case_uid, question=question, question_uid=question_uid, run_uid=run_uid)


@router.get("/authorities/{case_uid}/verify")
def authority_verify(matter_uid: str, case_uid: str, paragraph_number: int | None = Query(None, ge=0),
                     passage: str | None = Query(None, max_length=6000)):
    """What the corpus confirms about an authority, part by part: identity,
    court, date, citation, a passage if one is given, and whether its
    treatment has been checked."""
    access.reader(matter_uid)
    return items.verify(case_uid, paragraph_number=paragraph_number, passage=passage)


class RejectResult(StrictModel):
    reason: Optional[str] = Field(None, max_length=1000)
    question_uid: Optional[str] = None
    run_uid: Optional[str] = None


@router.post("/authorities/{case_uid}/reject")
def reject_result(matter_uid: str, case_uid: str, payload: RejectResult | None = None):
    """Set a search result aside: considered and not to be relied on, with why."""
    payload = payload or RejectResult()
    return items.reject_result(matter_uid, case_uid, reason=payload.reason, question_uid=payload.question_uid,
                               run_uid=payload.run_uid)


# ---------------------------------------------------------------------------
# Questions
# ---------------------------------------------------------------------------

class QuestionSource(StrictModel):
    type: Literal["record", "field", "document", "artifact", "entity", "note", "task"]
    uid: str = Field(..., min_length=1, max_length=120)
    label: Optional[str] = Field(None, max_length=300)


class QuestionIn(StrictModel):
    question: str = Field(..., min_length=5, max_length=1000)
    priority: Priority = "normal"
    notes: Optional[str] = Field(None, max_length=20000)
    source: Optional[QuestionSource] = None


class QuestionPatch(StrictModel):
    question: Optional[str] = Field(None, min_length=5, max_length=1000)
    priority: Optional[Priority] = None
    notes: Optional[str] = Field(None, max_length=20000)
    unresolved: Optional[list[str]] = Field(None, max_length=30)
    base_version: Optional[int] = Field(None, ge=1)
    note: Optional[str] = Field(None, max_length=500)


class StatusIn(StrictModel):
    status: QuestionStatus


class ConclusionIn(StrictModel):
    text: Optional[str] = Field(None, max_length=20000)
    #: The lawyer making this call adopts the position as their own note.
    adopt: bool = False
    unresolved: Optional[list[str]] = Field(None, max_length=30)


class CheckedIn(StrictModel):
    done: bool = True
    note: Optional[str] = Field(None, max_length=500)


@router.get("/questions")
def list_questions(matter_uid: str, status: Optional[Literal["open", "researching", "review_needed",
                                                            "sufficient_for_now", "resolved", "archived",
                                                            "active"]] = "active",
                   q: str | None = Query(None, max_length=200),
                   limit: int = Query(50, ge=1, le=100), offset: int = Query(0, ge=0)):
    return questions.listing(matter_uid, status=status, q=q, limit=limit, offset=offset)


@router.post("/questions", status_code=201)
def create_question(matter_uid: str, payload: QuestionIn):
    """Add a research question. The same question asked twice is one question
    (`duplicate: true` on the answer)."""
    return questions.create(matter_uid, payload.question, priority=payload.priority, notes=payload.notes,
                            source=payload.source.model_dump() if payload.source else None)


@router.get("/questions/{question_uid}")
def get_question(matter_uid: str, question_uid: str):
    """A question's workspace: its searches, authorities by stance, what was
    set aside, its position, what is unresolved, and how complete and fresh the
    research is. `completeness` is a list of what was looked at, not a score."""
    return questions.get(matter_uid, question_uid)


@router.patch("/questions/{question_uid}")
def update_question(matter_uid: str, question_uid: str, payload: QuestionPatch):
    patch = payload.model_dump(exclude_unset=True, exclude={"base_version", "note"})
    return questions.update(matter_uid, question_uid, patch, base_version=payload.base_version, note=payload.note)


@router.put("/questions/{question_uid}/status")
def set_question_status(matter_uid: str, question_uid: str, payload: StatusIn):
    """A lawyer says where the research stands. Nothing else sets this."""
    return questions.set_status(matter_uid, question_uid, payload.status)


@router.put("/questions/{question_uid}/conclusion")
def set_question_conclusion(matter_uid: str, question_uid: str, payload: ConclusionIn):
    """Write, change or clear the research position. Provisional unless
    `adopt` is true, in which case it is recorded as this lawyer's note."""
    return questions.set_conclusion(matter_uid, question_uid, payload.text, adopt=payload.adopt,
                                    unresolved=payload.unresolved)


@router.put("/questions/{question_uid}/checked/{key}")
def mark_question_checked(matter_uid: str, question_uid: str, key: CheckKey, payload: CheckedIn | None = None):
    """Record that a lawyer checked something themselves, elsewhere (the High
    Court's decisions, the bare Act), or take that back."""
    payload = payload or CheckedIn()
    return questions.mark_checked(matter_uid, question_uid, key, done=payload.done, note=payload.note)


@router.get("/questions/{question_uid}/versions")
def question_versions(matter_uid: str, question_uid: str):
    return questions.versions(matter_uid, question_uid)


@router.post("/questions/{question_uid}/versions/{version}/restore")
def restore_question_version(matter_uid: str, question_uid: str, version: int):
    """Put a question back to an earlier version. An adopted position comes
    back as provisional: adopting is something a lawyer does now."""
    return questions.restore_version(matter_uid, question_uid, version)


@router.delete("/questions/{question_uid}")
def delete_question(matter_uid: str, question_uid: str):
    """Remove a question. Its searches and saved research stay in the matter."""
    return questions.delete(matter_uid, question_uid)


# ---------------------------------------------------------------------------
# Saved research
# ---------------------------------------------------------------------------

class ItemIn(StrictModel):
    kind: ItemKind
    title: Optional[str] = Field(None, max_length=500)
    case_uid: Optional[str] = Field(None, max_length=80)
    paragraph_number: Optional[int] = Field(None, ge=0)
    passage: Optional[str] = Field(None, max_length=6000)
    proposition: Optional[str] = Field(None, max_length=4000)
    note: Optional[str] = Field(None, max_length=20000)
    stance: Stance = "unassessed"
    tags: list[str] = Field(default_factory=list, max_length=20)
    question_uid: Optional[str] = None
    run_uid: Optional[str] = None
    data: Optional[dict[str, Any]] = None
    visibility: Optional[Literal["private", "matter"]] = None


class ItemPatch(StrictModel):
    title: Optional[str] = Field(None, min_length=1, max_length=500)
    note: Optional[str] = Field(None, max_length=20000)
    proposition: Optional[str] = Field(None, max_length=4000)
    stance: Optional[Stance] = None
    tags: Optional[list[str]] = Field(None, max_length=20)
    question_uid: Optional[str] = None


class RejectIn(StrictModel):
    reason: Optional[str] = Field(None, max_length=1000)


class ShareIn(StrictModel):
    shared: bool = True


@router.get("/saved")
def list_saved(matter_uid: str, kind: ItemKind | None = None, stance: Stance | None = None,
               state: Literal["saved", "rejected", "archived", "all"] = "saved", tag: str | None = None,
               question_uid: str | None = None, collection_uid: str | None = None,
               q: str | None = Query(None, max_length=200),
               limit: int = Query(50, ge=1, le=100), offset: int = Query(0, ge=0)):
    """What this matter has saved. A private note is listed only for its author."""
    return items.listing(matter_uid, kind=kind, stance=stance, state=state, tag=tag, question_uid=question_uid,
                         collection_uid=collection_uid, q=q, limit=limit, offset=offset)


@router.post("/saved", status_code=201)
def save_item(matter_uid: str, payload: ItemIn):
    """Save an authority, a passage, a search, a report, a comparison or a
    note. An authority is checked against the corpus as it is saved, and the
    answer says what could and could not be verified."""
    return items.save(matter_uid, payload.kind, **payload.model_dump(exclude={"kind"}))


@router.get("/saved/{item_uid}")
def get_saved(matter_uid: str, item_uid: str):
    return items.get(matter_uid, item_uid)


@router.patch("/saved/{item_uid}")
def update_saved(matter_uid: str, item_uid: str, payload: ItemPatch):
    return items.update(matter_uid, item_uid, payload.model_dump(exclude_unset=True))


@router.post("/saved/{item_uid}/reject")
def reject_saved(matter_uid: str, item_uid: str, payload: RejectIn | None = None):
    """Set it aside: considered, not relied on. Kept, with the reason."""
    return items.reject(matter_uid, item_uid, reason=payload.reason if payload else None)


@router.post("/saved/{item_uid}/restore")
def restore_saved(matter_uid: str, item_uid: str):
    return items.restore(matter_uid, item_uid)


@router.post("/saved/{item_uid}/archive")
def archive_saved(matter_uid: str, item_uid: str):
    return items.archive(matter_uid, item_uid)


@router.put("/saved/{item_uid}/share")
def share_saved(matter_uid: str, item_uid: str, payload: ShareIn | None = None):
    """Share a private note with the matter's team, or take it back."""
    return items.share(matter_uid, item_uid, shared=payload.shared if payload else True)


@router.delete("/saved/{item_uid}")
def delete_saved(matter_uid: str, item_uid: str):
    return items.delete(matter_uid, item_uid)


# ---------------------------------------------------------------------------
# Collections
# ---------------------------------------------------------------------------

class CollectionIn(StrictModel):
    name: str = Field(..., min_length=1, max_length=200)
    description: Optional[str] = Field(None, max_length=2000)
    item_uids: list[str] = Field(default_factory=list, max_length=100)


class CollectionPatch(StrictModel):
    name: Optional[str] = Field(None, min_length=1, max_length=200)
    description: Optional[str] = Field(None, max_length=2000)
    state: Optional[Literal["active", "archived"]] = None


class CollectionItems(StrictModel):
    item_uids: list[str] = Field(..., min_length=1, max_length=100)


class CollectionCopy(StrictModel):
    name: Optional[str] = Field(None, max_length=200)


@router.get("/collections")
def list_collections(matter_uid: str, state: Literal["active", "archived", "all"] = "active"):
    return items.collections(matter_uid, state=state)


@router.post("/collections", status_code=201)
def create_collection(matter_uid: str, payload: CollectionIn):
    return items.create_collection(matter_uid, payload.name, description=payload.description,
                                   item_uids=payload.item_uids)


@router.get("/collections/{collection_uid}")
def get_collection(matter_uid: str, collection_uid: str):
    return items.collection(matter_uid, collection_uid)


@router.patch("/collections/{collection_uid}")
def update_collection(matter_uid: str, collection_uid: str, payload: CollectionPatch):
    return items.update_collection(matter_uid, collection_uid, name=payload.name, description=payload.description,
                                   state=payload.state)


@router.post("/collections/{collection_uid}/items")
def add_collection_items(matter_uid: str, collection_uid: str, payload: CollectionItems):
    return items.add_to_collection(matter_uid, collection_uid, payload.item_uids)


@router.delete("/collections/{collection_uid}/items/{item_uid}")
def remove_collection_item(matter_uid: str, collection_uid: str, item_uid: str):
    """Take an item out of a collection. It stays saved."""
    return items.remove_from_collection(matter_uid, collection_uid, item_uid)


@router.post("/collections/{collection_uid}/duplicate", status_code=201)
def duplicate_collection(matter_uid: str, collection_uid: str, payload: CollectionCopy | None = None):
    return items.duplicate_collection(matter_uid, collection_uid, name=payload.name if payload else None)


@router.delete("/collections/{collection_uid}")
def delete_collection(matter_uid: str, collection_uid: str):
    """Remove a collection. What was in it stays saved; the judgments were never its."""
    return items.delete_collection(matter_uid, collection_uid)


# ---------------------------------------------------------------------------
# Treatment, the citation network, the other side, similar cases
# ---------------------------------------------------------------------------

class WithQuestion(StrictModel):
    question_uid: Optional[str] = None


@router.get("/authorities/{case_uid}/treatment")
def authority_treatment(matter_uid: str, case_uid: str):
    """How later judgments in this corpus speak of an authority, as far as it
    has been read: each finding a passage, grouped, with how far the reading
    went. `status_line` never says "good law"."""
    return treatment.view(matter_uid, case_uid)


@router.post("/authorities/{case_uid}/treatment/check")
def check_authority_treatment(matter_uid: str, case_uid: str, payload: WithQuestion | None = None):
    """Read more of the judgments that cite it. By fixed rules, from their own
    paragraphs; no model. Call again to read further."""
    return treatment.check(matter_uid, case_uid, question_uid=payload.question_uid if payload else None)


@router.get("/authorities/{case_uid}/network")
def authority_network(matter_uid: str, case_uid: str):
    """Who cites an authority and what it cites, in groups (negative and
    positive treatment where read, recent, influential), capped."""
    return treatment.network(matter_uid, case_uid)


class ContraryIn(StrictModel):
    query: Optional[str] = Field(None, max_length=1000)
    question_uid: Optional[str] = None
    limit: int = Field(20, ge=1, le=50)


@router.post("/contrary")
def contrary_authorities(matter_uid: str, payload: ContraryIn, request: Request = None):
    """Contrary authorities: the same point searched with the words of a
    different conclusion, and what later judgments were read as saying against
    the authorities this matter saved. Leads to read, never a finding."""
    if not (payload.query or "").strip() and not payload.question_uid:
        raise HTTPException(status_code=422, detail="Say what point to look for the other side of.")
    return _run("casespace.research.search", {"kind": "contrary", "matter_uid": matter_uid, "query": payload.query,
                                              "question_uid": payload.question_uid, "limit": payload.limit}, request)


class SimilarIn(StrictModel):
    #: More about the facts, in general terms, to compare beside what the matter records.
    describe: Optional[str] = Field(None, max_length=500)
    question_uid: Optional[str] = None
    limit: int = Field(15, ge=1, le=50)


@router.post("/similar")
def similar_cases(matter_uid: str, payload: SimilarIn | None = None, request: Request = None):
    """Judgments close in meaning to what this matter records, each saying why
    it resembles the matter and why it differs. A reason to read sooner; not a
    prediction."""
    payload = payload or SimilarIn()
    return _run("casespace.research.search", {"kind": "similar", "matter_uid": matter_uid, "query": payload.describe,
                                              "question_uid": payload.question_uid, "limit": payload.limit}, request)


# ---------------------------------------------------------------------------
# Provisions, judicial context
# ---------------------------------------------------------------------------

@router.get("/provisions")
def provision_page(matter_uid: str, name: str = Query(..., min_length=2, max_length=200),
                   limit: int = Query(15, ge=1, le=40), request: Request = None):
    """Where judgments in this corpus discuss an Act, an Article or a section.
    Not the text of the law: `unavailable` says, first, what this page cannot
    show (the current text, amendments, commencement)."""
    return _run("casespace.research.search", {"kind": "provision", "matter_uid": matter_uid, "query": name,
                                              "limit": limit}, request)


@router.get("/judicial-context")
def judicial_context(matter_uid: str, judge: str = Query(..., min_length=3, max_length=120),
                     topic: str | None = Query(None, max_length=200), limit: int = Query(10, ge=1, le=30),
                     request: Request = None):
    """Judgments whose text mentions a judge, for reading. No statistics are
    given, and the answer says why: this corpus does not reliably record the
    bench, and records no outcome."""
    return _run("casespace.research.search", {"kind": "judicial", "matter_uid": matter_uid, "query": judge,
                                              "topic": topic, "limit": limit}, request)


# ---------------------------------------------------------------------------
# Compare with this matter
# ---------------------------------------------------------------------------

class CompareIn(StrictModel):
    question_uid: Optional[str] = None
    #: What to compare on, in general terms.
    focus: Optional[str] = Field(None, max_length=400)


@router.get("/authorities/{case_uid}/compare")
def compare_table(matter_uid: str, case_uid: str):
    """This matter and a judgment, side by side, from what is recorded on each.
    Where a side is not recorded it says so. No conclusion is drawn."""
    return compare.table(matter_uid, case_uid)


@router.post("/authorities/{case_uid}/compare")
def compare_analysis(matter_uid: str, case_uid: str, payload: CompareIn | None = None, request: Request = None):
    """Madhav's comparison: potentially relevant similarities and material
    differences to review, each point labelled with its source, checked, and
    kept as a run. It does not say how this matter will be decided."""
    payload = payload or CompareIn()
    return _run("casespace.research.compare", {"matter_uid": matter_uid, "case_uid": case_uid,
                                               "question_uid": payload.question_uid, "focus": payload.focus}, request)


# ---------------------------------------------------------------------------
# Research from something in the matter, and carrying research back into it
# ---------------------------------------------------------------------------

class SuggestIn(StrictModel):
    type: Literal["record", "field", "passage", "draft_sentence"]
    uid: Optional[str] = Field(None, max_length=120)
    text: Optional[str] = Field(None, max_length=600)


class TakeUpIn(StrictModel):
    question: str = Field(..., min_length=5, max_length=1000)
    source: QuestionSource


class ToArgumentIn(StrictModel):
    argument_uid: str
    #: The lawyer has reviewed what is not verified, and carries it anyway.
    acknowledge: bool = False


class ForDraftIn(StrictModel):
    item_uids: list[str] = Field(..., min_length=1, max_length=20)
    acknowledge: bool = False


class ToContextIn(StrictModel):
    kind: Literal["provision", "issue"]
    value: str = Field(..., min_length=3, max_length=500)
    question_uid: Optional[str] = None


@router.post("/suggest")
def suggest_questions(matter_uid: str, payload: SuggestIn):
    """"Research this": questions that could be asked about a record (a
    potential contradiction, a hearing, an evidence item), a detail, a passage
    or a sentence of a draft. Suggestions only; none is created."""
    return from_object.suggest(matter_uid, payload.type, uid=payload.uid, text=payload.text)


@router.post("/suggest/accept", status_code=201)
def accept_suggestion(matter_uid: str, payload: TakeUpIn):
    """A lawyer takes up a suggested question. It is created as theirs, and
    remembers what it was asked about."""
    return transfer.question_from_suggestion(matter_uid, payload.question, payload.source.model_dump())


@router.post("/saved/{item_uid}/to-argument")
def authority_to_argument(matter_uid: str, item_uid: str, payload: ToArgumentIn):
    """Link a saved authority to an argument of the matter. If its
    verification is incomplete, the first call answers 409
    `verification_required` naming what is unverified; `acknowledge: true`
    records that the lawyer reviewed it."""
    return transfer.to_argument(matter_uid, item_uid, payload.argument_uid, acknowledge=payload.acknowledge)


@router.post("/for-draft")
def authorities_for_draft(matter_uid: str, payload: ForDraftIn):
    """Saved authorities as the `case_citations` a drafting request takes:
    each citation with the proposition the lawyer wrote for it. Nothing Madhav
    wrote about a judgment is carried as if the judgment said it."""
    return transfer.for_draft(matter_uid, payload.item_uids, acknowledge=payload.acknowledge)


@router.post("/to-context")
def research_to_context(matter_uid: str, payload: ToContextIn):
    """Carry something research turned up into the matter: a provision is
    offered for review (never recorded directly); a question becomes an issue."""
    return transfer.to_context(matter_uid, payload.kind, payload.value, question_uid=payload.question_uid)


# ---------------------------------------------------------------------------
# Deep research
# ---------------------------------------------------------------------------

class DeepIn(StrictModel):
    query: Optional[str] = Field(None, max_length=1000)
    question_uid: Optional[str] = None
    options: Optional[Options] = None
    #: Leave the draft position out, for a report made of what was found only.
    write_position: bool = True


def _submit_deep(matter_uid: str, run_uid: str, request: Request | None) -> dict[str, Any]:
    from Backend.orchestration import request_manager as rm
    from Backend.orchestration.contracts import OrchestrationError

    try:
        handle = rm.submit("casespace.research.deep", {"matter_uid": matter_uid, "run_uid": run_uid},
                           idempotency_key=rm.idempotency_key_from(request))
    except OrchestrationError as err:
        headers = {"Retry-After": str(max(1, int(round(err.retry_after_s))))} if err.retry_after_s else None
        raise HTTPException(status_code=int(err.data.get("http_status", err.spec.http_status)), headers=headers,
                            detail={"code": err.code, "message": err.detail}) from None
    return handle.accepted()


@router.post("/deep", status_code=202)
def start_deep_research(matter_uid: str, payload: DeepIn, request: Request = None):
    """Start deep research: frame, search, similar cases, the other side,
    treatment, provisions and a draft position, as one background job. Answers
    at once with the run to watch. Stop it with `POST /jobs/{job_id}/cancel`."""
    if not (payload.query or "").strip() and not payload.question_uid:
        raise HTTPException(status_code=422, detail="Ask a question or name a research question.")
    started = deep.start(matter_uid, query=payload.query, question_uid=payload.question_uid,
                         options={**_options(payload.options), "write_position": payload.write_position})
    return {**started, "job": _submit_deep(matter_uid, started["run_uid"], request)}


@router.get("/deep/{run_uid}")
def deep_research_report(matter_uid: str, run_uid: str):
    """The report as it stands: nineteen sections, each filled, not reached
    yet, or saying why it cannot be filled here. Readable while the job runs."""
    return deep.report(matter_uid, run_uid)


@router.post("/deep/{run_uid}/resume", status_code=202)
def resume_deep_research(matter_uid: str, run_uid: str, request: Request = None):
    """Carry on a stopped or partly finished run from the first part that did
    not finish. Finished parts are not run again."""
    access.writer(matter_uid)
    report = deep.report(matter_uid, run_uid)
    if report["status"] in ("complete", "running"):
        raise HTTPException(status_code=409, detail={
            "code": "not_resumable", "message": "This research is still running." if report["status"] == "running"
            else "This research finished. There is nothing to resume."})
    return {"run_uid": run_uid, "job": _submit_deep(matter_uid, run_uid, request)}


# ---------------------------------------------------------------------------
# Staying current, the web, export
# ---------------------------------------------------------------------------

@router.post("/monitor")
def check_freshness(matter_uid: str, request: Request = None):
    """Has anything appeared since each question was last researched, or since
    a saved authority's treatment was read? Returns prompts to review. Changes
    no position, no status and nothing saved."""
    return _run("casespace.research.search", {"kind": "monitor", "matter_uid": matter_uid}, request)


class WebIn(StrictModel):
    query: str = Field(..., min_length=3, max_length=600)
    limit: int = Field(8, ge=1, le=10)


@router.get("/web")
def web_state(matter_uid: str):
    """Whether the web can be searched for this matter, for this person, now;
    if not, why; and exactly what would be sent."""
    return web_service.state(matter_uid)


@router.post("/web")
def web_search(matter_uid: str, payload: WebIn):
    """Search the public web, if a provider is configured and everything
    allows it. Only a sanitised, general legal question is sent. With no
    provider (the default) the answer is `searched: false` and the reason."""
    return web_service.search(matter_uid, payload.query, limit=payload.limit)


@router.post("/questions/{question_uid}/memo", status_code=201)
def export_memo(matter_uid: str, question_uid: str):
    """A research memo for a question, assembled from what was saved and
    created as a draft of the matter. Export it with the artifact routes."""
    return export.memo(matter_uid, question_uid)


class AuthorityListIn(StrictModel):
    question_uid: Optional[str] = None
    collection_uid: Optional[str] = None


@router.post("/authority-list", status_code=201)
def export_authority_list(matter_uid: str, payload: AuthorityListIn | None = None):
    payload = payload or AuthorityListIn()
    return export.authority_list(matter_uid, question_uid=payload.question_uid,
                                 collection_uid=payload.collection_uid)


# ---------------------------------------------------------------------------
# The trail
# ---------------------------------------------------------------------------

@router.get("/trail")
def research_trail(matter_uid: str, question_uid: str | None = None, limit: int = Query(50, ge=1, le=200),
                   before: int | None = Query(None, ge=1)):
    """How this matter's research was done: what was asked, searched, opened,
    saved, set aside, checked and concluded, by whom and when."""
    return access.trail(matter_uid, question_uid=question_uid, limit=limit, before=before)
