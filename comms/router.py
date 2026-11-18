"""Communications — Madhav.ai staff only.

    GET    /platform/comms                               what is drafted, scheduled and sent
    GET    /platform/comms/announcements                  the list
    POST   /platform/comms/announcements                  draft one
    POST   /platform/comms/announcements/preview          how many people an audience is
    GET    /platform/comms/announcements/{uid}            one, with its delivery evidence
    POST   /platform/comms/announcements/{uid}/send       resolve, record, deliver
    POST   /platform/comms/announcements/{uid}/cancel     before it goes out

    GET    /platform/comms/templates                      staff-authored text, versioned
    POST   /platform/comms/templates                      a new one
    GET    /platform/comms/templates/transactional        the text that is not editable
    GET    /platform/comms/templates/{key}                one, with every version
    POST   /platform/comms/templates/{key}/versions       revise it
    POST   /platform/comms/templates/{key}/retire         stop offering it

## Delivery evidence stops where the channel does

Every reply that reports delivery carries `states_reported` and
`not_knowable`. This deployment sends mail over SMTP with no provider
callbacks, so `queued`, `sent` and `failed` are facts and `delivered`,
`bounced`, `complained`, `opened` and `clicked` are not. They are reported as
unavailable rather than as zero, because a zero on a screen is read as a
measurement.

## No route here reads a customer's work

An audience is an organization, a sector, an organization type, a role or a
plan — all of them platform facts that live beside the tenant. There is no way
to select recipients by what a firm has in its matters, and
`authz_leakage_check` holds this router to it with the rest of `/platform`.
"""
from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, HTTPException, Query
from pydantic import Field

from Backend.authz import guard
from Backend.comms import announcements, templates
from Backend.security.models import StrictModel

router = APIRouter(prefix="/platform/comms", tags=["Platform communications"])


def _current():
    return guard.principal()


@router.get("")
def summary():
    """What is drafted, scheduled, sending and sent — and what can be proved."""
    guard.require_capability("platform.comms.read")
    return announcements.summary()


# ---------------------------------------------------------------------------
# Announcements
# ---------------------------------------------------------------------------

@router.get("/announcements")
def list_announcements(state: str | None = Query(default=None, max_length=20),
                       limit: int = Query(50, ge=1, le=200)):
    guard.require_capability("platform.comms.read")
    return {"results": announcements.listing(state=state, limit=limit),
            "configured": announcements.available(),
            "audiences": announcements.AUDIENCES}


class AudiencePreview(StrictModel):
    audience_kind: Literal["everyone", "organization", "sector", "org_type", "role", "plan"]
    audience_value: str | None = Field(default=None, max_length=120)


@router.post("/announcements/preview")
def preview_audience(payload: AudiencePreview):
    """How many people that audience is, before anything is sent.

    Only `platform.comms.read`: knowing the size of a set is how somebody
    avoids sending to the wrong one, and counting is not sending.
    """
    return announcements.preview(_current(), audience_kind=payload.audience_kind,
                                 audience_value=payload.audience_value)


class Draft(StrictModel):
    title: str = Field(min_length=4, max_length=200)
    body: str = Field(min_length=10, max_length=20_000)
    audience_kind: Literal["everyone", "organization", "sector", "org_type", "role", "plan"]
    audience_value: str | None = Field(default=None, max_length=120)
    send_in_app: bool = True
    send_email: bool = False
    #: Leave unset to keep it a draft. A scheduled announcement is still sent
    #: by a person with the capability — the clock reports that it is due, and
    #: does not send it, because a schedule must not become a way to send
    #: without a permission check.
    scheduled_at: str | None = Field(default=None, max_length=40)


@router.post("/announcements", status_code=201)
def draft_announcement(payload: Draft):
    return announcements.draft(
        _current(), title=payload.title, body=payload.body,
        audience_kind=payload.audience_kind, audience_value=payload.audience_value,
        send_in_app=payload.send_in_app, send_email=payload.send_email,
        scheduled_at=payload.scheduled_at)


@router.get("/announcements/{uid}")
def one_announcement(uid: str):
    guard.require_capability("platform.comms.read")
    row = announcements.detail(uid)
    if row is None:
        raise HTTPException(status_code=404, detail="No such announcement.")
    return row


class Send(StrictModel):
    #: Required in practice for a broad audience, because the approval it
    #: raises has a reason floor of its own.
    reason: str | None = Field(default=None, max_length=1000)
    password: str | None = Field(default=None, max_length=200)
    totp: str | None = Field(default=None, max_length=12)


@router.post("/announcements/{uid}/send")
def send_announcement(uid: str, payload: Send | None = None):
    """Resolve the audience, write the list down, then deliver.

    Calling it again finishes anybody still queued and writes to nobody
    twice — a partial unique index per announcement, channel and person is what
    makes that safe.
    """
    body = payload or Send()
    return announcements.send(_current(), uid, reason=body.reason or "",
                              password=body.password, totp=body.totp)


class Cancel(StrictModel):
    reason: str = Field(min_length=10, max_length=1000)


@router.post("/announcements/{uid}/cancel")
def cancel_announcement(uid: str, payload: Cancel):
    return announcements.cancel(_current(), uid, reason=payload.reason)


# ---------------------------------------------------------------------------
# Templates
# ---------------------------------------------------------------------------

@router.get("/templates")
def list_templates(include_retired: bool = Query(default=False)):
    guard.require_capability("platform.comms.read")
    return {"results": templates.listing(include_retired=include_retired),
            "configured": templates.available(),
            "placeholders": templates.PLACEHOLDERS}


@router.get("/templates/transactional")
def transactional_text():
    """The fixed text this system sends, as the code holds it.

    Read-only, and the response says so. The body of a security notice is part
    of a security guarantee and the wording of an invitation is part of a
    sign-in flow; neither belongs behind a text box. Shown so that "what does
    it actually say" is answerable without reading the source.
    """
    guard.require_capability("platform.comms.read")
    return templates.transactional()


class NewTemplate(StrictModel):
    key: str = Field(min_length=3, max_length=48)
    name: str = Field(min_length=3, max_length=120)
    subject: str = Field(min_length=3, max_length=200)
    body: str = Field(min_length=10, max_length=20_000)
    description: str | None = Field(default=None, max_length=500)


@router.post("/templates", status_code=201)
def create_template(payload: NewTemplate):
    return templates.create(_current(), key=payload.key, name=payload.name,
                            subject=payload.subject, body=payload.body,
                            description=payload.description)


@router.get("/templates/{key}")
def one_template(key: str):
    guard.require_capability("platform.comms.read")
    row = templates.detail(key)
    if row is None:
        raise HTTPException(status_code=404, detail="No such template.")
    return row


class Revision(StrictModel):
    subject: str = Field(min_length=3, max_length=200)
    body: str = Field(min_length=10, max_length=20_000)
    reason: str = Field(min_length=10, max_length=1000)


@router.post("/templates/{key}/versions", status_code=201)
def revise_template(key: str, payload: Revision):
    return templates.revise(_current(), key, subject=payload.subject, body=payload.body,
                            reason=payload.reason)


@router.post("/templates/{key}/retire")
def retire_template(key: str, payload: Cancel):
    return templates.retire(_current(), key, reason=payload.reason)
