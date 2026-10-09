from __future__ import annotations

from typing import Literal, Optional

from fastapi import APIRouter, Request
from pydantic import Field

from Backend.security.models import StrictModel

router = APIRouter(prefix="/study", tags=["Study Mode"])

#: Spelled out rather than built from `templates.TEMPLATE_IDS`: a request with a
#: template this backend does not have is refused by name (422), and the schema
#: says which six there are. `study_check.py` asserts the two lists agree.
TemplateId = Literal["constitutional-validity", "compare-procedures", "summarize-case-law",
                     "check-citations", "explain-judgment", "understand-doctrine"]


class StudyRequest(StrictModel):
    question: str = Field(..., min_length=1, max_length=2000)
    #: The opening the question was started from, if one was picked.
    template: Optional[TemplateId] = None


@router.post("/answer/stream")
def answer_stream(payload: StudyRequest, request: Request):
    """Answer one study question, streamed as a durable job.

    Frames, in order: `stage` (`retrieving`, `generating`, `validating`; each
    carries the `job_id`), `token` (provisional text, repeated), then `done`
    with the result — the answer, its `verification_status`, and the passages it
    rests on, each with the `case_uid` that opens its judgment.

    Stop is `POST /jobs/{job_id}/cancel`, and a stopped question keeps nothing.
    Closing the response closes the view only; `GET /jobs/{job_id}/events`
    reattaches. A committed answer is kept as a session of type `study`, whose
    uid the `done` frame carries.
    """
    from Backend.orchestration import request_manager as rm

    if not rm.enforced():
        # ORCHESTRATION_ENFORCED=false only: no queue and no job, so there is
        # nothing to stream or stop. The same result, as one blocking body.
        from Backend.study import service

        internal = service.answer_question(payload.question, payload.template)
        presented = service.present(payload.question, internal)
        if internal["status"] == "ok":
            presented["session_uid"] = service.record(payload.question, presented)
        return presented
    handle = rm.submit("study.answer", payload.model_dump(mode="json"),
                       idempotency_key=rm.idempotency_key_from(request))
    return rm.sse_response(rm.stream(handle))
