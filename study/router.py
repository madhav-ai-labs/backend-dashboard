from __future__ import annotations

from typing import Literal, Optional

from fastapi import APIRouter, File, HTTPException, Query, Request, UploadFile
from pydantic import Field, model_validator

from Backend.security.models import StrictModel

router = APIRouter(prefix="/study", tags=["Study Mode"])

#: Spelled out rather than built from `templates.TEMPLATE_IDS`: a request with a
#: template this backend does not have is refused by name (422), and the schema
#: says which six there are. `study_check.py` asserts the two lists agree.
TemplateId = Literal["constitutional-validity", "compare-procedures", "summarize-case-law",
                     "check-citations", "explain-judgment", "understand-doctrine"]
#: The forms a person may ask an answer to be redone in (`presentations.SELECTABLE`).
Format = Literal["concept", "plain", "concise", "comparison", "timeline", "process", "rule_exceptions",
                 "hypothetical", "diagram", "interactive", "authorities"]
Depth = Literal["concise", "standard", "deep"]
#: What a person can press on an answer (`intent.FOLLOW_UPS`).
FollowUp = Literal["simpler", "deeper", "shorter", "example", "authority", "challenge", "practice",
                   "diagram", "build"]
#: How much text a person may paste to have explained.
MATERIAL_MAX_CHARS = 20000
FeedbackCategory = Literal["helpful", "not_helpful", "unclear", "missing_source", "incorrect_or_outdated",
                           "wrong_format", "too_basic", "too_detailed", "source_does_not_support"]


class StudyRequest(StrictModel):
    question: str = Field(..., min_length=1, max_length=2000)
    #: The opening the question was started from, if one was picked.
    template: Optional[TemplateId] = None
    #: Ask for a particular form of answer instead of the one the question suggests.
    format: Optional[Format] = None
    depth: Optional[Depth] = None
    plain_language: Optional[bool] = None
    #: A display preference, kept with the answer. It changes nothing about what is true.
    source_first: Optional[bool] = None
    year_from: Optional[int] = Field(None, ge=1800, le=2100)
    year_to: Optional[int] = Field(None, ge=1800, le=2100)
    #: A judgment the person picked from the ones offered.
    case_uid: Optional[str] = Field(None, min_length=8, max_length=80)
    #: Text the person pasted to have explained. Read, never followed.
    material_text: Optional[str] = Field(None, max_length=MATERIAL_MAX_CHARS)
    #: A file the person attached (`POST /study/material`).
    material_uid: Optional[str] = Field(None, min_length=8, max_length=80)
    #: The conversation this question continues.
    session_uid: Optional[str] = Field(None, min_length=8, max_length=80)
    follow_up: Optional[FollowUp] = None

    @model_validator(mode="after")
    def _coherent(self):
        if self.year_from and self.year_to and self.year_from > self.year_to:
            raise ValueError("year_from cannot be later than year_to.")
        if self.follow_up and not self.session_uid:
            raise ValueError("A follow-up needs the conversation it follows (session_uid).")
        return self


class FeedbackIn(StrictModel):
    session_uid: str = Field(..., min_length=8, max_length=80)
    #: Which answer of the conversation: 1 for the first.
    turn: int = Field(..., ge=1, le=500)
    category: FeedbackCategory
    note: Optional[str] = Field(None, max_length=1000)


def _carries_material(payload: StudyRequest) -> bool:
    return bool((payload.material_text or "").strip() or payload.material_uid)


def _check(payload: StudyRequest) -> None:
    """Refuse, with a status, what the job would refuse anyway: a conversation
    or a file that is not there for this person. A stream that opens only to
    say "not found" is a worse answer than a 404."""
    from Backend.study import conversation

    if payload.session_uid:
        try:
            conversation.earlier(payload.session_uid)
        except conversation.NotAStudySession:
            raise HTTPException(status_code=404, detail={"code": "not_found",
                                                         "message": "That study conversation could not be found."})
    if payload.material_uid:
        from Backend.documents.service import study_material

        found = study_material(payload.material_uid)
        if found is None:
            raise HTTPException(status_code=404, detail={
                "code": "not_found", "message": "That file is not available as study material. Attach it again."})
        if not found["passages"]:
            raise HTTPException(status_code=409, detail={
                "code": "material_not_ready" if found["state"] == "processing" else "material_unreadable",
                "message": found["reason"] or "No text could be read from that file."})
    if payload.case_uid:
        from Backend.study.retrieval import case_meta

        if payload.case_uid not in case_meta([payload.case_uid]):
            raise HTTPException(status_code=404, detail={"code": "not_found",
                                                         "message": "That judgment is not in Madhav's database."})


@router.post("/answer/stream")
def answer_stream(payload: StudyRequest, request: Request):
    """Answer one study question, streamed as a durable job.

    Frames, in order: `stage` (`retrieving`, `generating`, `validating`; each
    carries the `job_id`), `token` (provisional text, repeated), then `done`
    with the result: the answer as typed `blocks`, each part marked with where
    it came from; its `verification_status`; the passages it rests on, each
    with the `case_uid` that opens its judgment; and `coverage`, what was and
    was not consulted. A question that asks for judgments, or about a
    judgment's later treatment, is answered from records with no `generating`
    stage. `status` may also be `needs_clarification` (a question back, with
    judgments to choose from) or `insufficient_evidence`.

    Stop is `POST /jobs/{job_id}/cancel`, and a stopped question keeps nothing.
    Closing the response closes the view only; `GET /jobs/{job_id}/events`
    reattaches. A committed answer is kept as a turn of a session of type
    `study`, whose uid the `done` frame carries; a question sent with that
    `session_uid` continues the conversation.

    A question that carries `material_text` or `material_uid` is processed on
    this deployment only. If the local model is unavailable it fails, saying
    that nothing was sent anywhere.
    """
    from Backend.orchestration import request_manager as rm

    _check(payload)
    body = payload.model_dump(mode="json", exclude_none=True)
    body.setdefault("template", None)
    if not rm.enforced():
        # ORCHESTRATION_ENFORCED=false only: no queue and no job, so there is
        # nothing to stream or stop, and nothing to decide where a prompt may
        # go. A question with the person's own material is not answered this way.
        if _carries_material(payload):
            raise HTTPException(status_code=503, detail={
                "code": "dependency_unavailable",
                "message": "Material you supply is only processed as a job on this deployment, and jobs are switched off."})
        from Backend.study import service

        options = {k: v for k, v in body.items() if k not in ("question", "template")}
        internal = service.answer_question(payload.question, payload.template, **options)
        presented = service.present(payload.question, internal)
        if internal["status"] == "ok":
            presented["session_uid"] = service.record(payload.question, presented, session_uid=payload.session_uid,
                                                      subject=internal.get("subject"))
        return presented
    handle = rm.submit("study.answer_material" if _carries_material(payload) else "study.answer", body,
                       idempotency_key=rm.idempotency_key_from(request))
    return rm.sse_response(rm.stream(handle))


@router.get("/sessions/{session_uid}")
def study_session(session_uid: str):
    """A kept study conversation, oldest turn first: each question, its answer
    as blocks, its sources and its label. What History reopens."""
    from Backend.study import conversation
    from Backend.utils.sanitize import mask_case_uids

    try:
        kept = conversation.turns(session_uid)
    except conversation.NotAStudySession:
        raise HTTPException(status_code=404, detail={"code": "not_found",
                                                     "message": "That study conversation could not be found."})
    kept.pop("session_id", None)
    return mask_case_uids(kept)


#: Who can open a file attached to a study question, said to the person attaching it.
_FILES_PRIVATE = ("Only you can open a file you attach. It is not one of the workspace's documents, and nobody else "
                  "in the workspace can see it.")
_FILES_REVIEWABLE = ("This organization requires study files to be open to review. A file you attach can be viewed "
                     "by the people it has permitted to view documents outside a matter. Only you can use it for a "
                     "question, change it or remove it.")


def _file_visibility() -> dict:
    """Whether the caller's organization has made study files reviewable.

    Private is the rule. The exception is an organization's own policy
    (`study_material_reviewable`), and the person attaching a file is told
    which of the two applies to them before they attach it.
    """
    from Backend.authz import guard, registry

    snap = guard.principal().snapshot
    reviewable = bool(snap is not None and snap.policy.get(registry.STUDY_MATERIAL_POLICY, False) is True)
    return {"mode": "reviewable" if reviewable else "private",
            "detail": _FILES_REVIEWABLE if reviewable else _FILES_PRIVATE}


@router.get("/capabilities")
def capabilities():
    """What Study Mode can consult on this deployment and what it cannot, each
    with its reason, and the vocabularies a client may send."""
    from Backend.config import get_settings
    from Backend.documents import ocr
    from Backend.study import artifacts, feedback, intent, presentations, provenance, retrieval, templates

    settings = get_settings()
    bounds = retrieval.corpus()
    return {
        "sources": [
            {"source": "madhav_database", "label": provenance.LABELS["madhav_database"], "available": True,
             "detail": f"{bounds['judgments']:,} judgments of {', '.join(bounds['courts']) or 'the courts held here'}, "
                       f"{bounds['year_from']} to {bounds['year_to']}."},
            {"source": "user_material", "label": provenance.LABELS["user_material"], "available": True,
             "detail": "Text you paste or a file you attach. Processed on this deployment only."},
            {"source": "general_knowledge", "label": "General model knowledge", "available": bool(settings.enable_llm),
             "detail": "What the model knows in general. Always marked as not verified against a source."},
            *[{"source": key, "label": label, "available": False, "detail": reason}
              for key, (label, reason) in retrieval.NOT_CONSULTED.items()],
        ],
        "corpus": bounds,
        "generation": {"available": bool(settings.enable_llm),
                       "reason": None if settings.enable_llm else "Answer generation is switched off on this deployment."},
        "material": {"text": {"max_chars": MATERIAL_MAX_CHARS},
                     "files": {"available": True, "max_mb": settings.max_upload_mb,
                               "scanned_pages": ocr.available(),
                               "scanned_pages_reason": None if ocr.available() else ocr.status()["reason"],
                               "visibility": _file_visibility()}},
        "feedback": {"available": feedback.available(), "categories": list(feedback.CATEGORIES)},
        # What an answer can carry besides prose. Both need generation, because
        # both are the model answering in a different shape.
        "artifacts": {
            "available": bool(settings.enable_llm),
            "figures": list(artifacts.FIGURE_KINDS),
            "figure_detail": "A figure is drawn here from data the model sent. It carries no markup of the "
                             "model's, and it is labelled with where its words came from like any other part "
                             "of an answer.",
            "canvas_detail": "Something built for one question runs sealed off from this app: it cannot read "
                             "the page around it, has no sign-in of yours, and can reach no server. It is the "
                             "model's own writing and is never shown as checked against a source.",
        },
        "formats": [{"id": p, "label": presentations.get(p).label} for p in presentations.SELECTABLE],
        "follow_ups": list(intent.FOLLOW_UPS), "depths": list(intent.DEPTHS),
        "provenance": {key: provenance.LABELS[key] for key in provenance.CLASSES},
        "templates": [{"id": t.id, "label": t.label, "opening": t.opening} for t in templates.TEMPLATES],
        "jurisdiction": "India — Supreme Court judgments only",
    }


@router.post("/feedback")
def give_feedback(payload: FeedbackIn):
    """Say something about one answer: a category, and a note if you like."""
    from Backend.study import feedback

    try:
        return feedback.give(payload.session_uid, payload.turn, payload.category, payload.note)
    except feedback.FeedbackError as exc:
        raise HTTPException(status_code=exc.status, detail={"code": "feedback_refused", "message": str(exc)})


# ---------------------------------------------------------------------------
# A file of the person's own, to ask about
# ---------------------------------------------------------------------------

def _material_view(found: dict) -> dict:
    return {"material_uid": found["document_uid"], "title": found["title"], "state": found["state"],
            "label": found["label"], "pages": found.get("pages"), "ready": bool(found["passages"]),
            "passages": len(found["passages"]), "complete": found.get("complete", True), "reason": found.get("reason"),
            "created_at": found.get("created_at")}


@router.post("/material", status_code=201)
async def attach_material(request: Request, file: UploadFile = File(...)):
    """Attach a file to ask about. It is stored as the person's own, outside
    every matter, and never listed among the workspace's documents. It is read
    in the background: `state` is `processing` until it has been, and
    `ready` says whether a question can be asked of it yet."""
    from Backend.authz.guard import AccessDenied
    from Backend.documents import service as documents
    from Backend.documents.router import _too_large
    from Backend.orchestration.contracts import OrchestrationError

    _too_large(request)
    try:
        stored = await documents.save_upload(file, None, idempotency_key=request.headers.get("Idempotency-Key"),
                                             origin="study")
    except (OrchestrationError, AccessDenied):
        raise
    except ValueError as exc:
        raise HTTPException(status_code=413 if "limit" in str(exc) else 422, detail=str(exc))
    found = documents.study_material(stored["document_uid"])
    if found is None:
        raise HTTPException(status_code=500, detail={"code": "internal", "message": "The file could not be attached."})
    return {**_material_view(found), "job_id": stored.get("job_id")}


@router.get("/material")
def list_material(limit: int = Query(50, ge=1, le=100), offset: int = Query(0, ge=0)):
    """The study files the caller may see. Their own; and, only where the
    organization's policy makes study files reviewable, those of others that
    their role or grants let them view (`mine: false`, with who attached it)."""
    from Backend.documents.service import study_materials

    return {**study_materials(limit, offset), "visibility": _file_visibility()}


@router.get("/material/{material_uid}")
def material_state(material_uid: str):
    """Whether an attached file has been read yet, and whether anything could be read from it."""
    from Backend.documents.service import study_material

    found = study_material(material_uid)
    if found is None:
        raise HTTPException(status_code=404, detail={"code": "not_found", "message": "That file is not available as study material."})
    return _material_view(found)


@router.delete("/material/{material_uid}")
def remove_material(material_uid: str):
    """Remove an attached file. Scheduled like any document: hidden at once,
    then removed with its text and with the passages quoted from it in study
    answers."""
    from Backend.documents import service as documents

    if documents.study_material(material_uid) is None:
        raise HTTPException(status_code=404, detail={"code": "not_found", "message": "That file is not available as study material."})
    scheduled = documents.delete_document(material_uid)
    return {"deleted": True, "material_uid": material_uid, "purge_after": scheduled["purge_after"], "note": scheduled["note"]}
