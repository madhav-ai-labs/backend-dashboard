"""Client communication — the lawyer's side.

Two groups of routes, split by what they belong to:

    /casespace/{matter_uid}/clients    the client as part of a matter's people
    /clients/{client_uid}/consent      consent, which is about a client
    /client-updates                    the outbox, which is practice-wide

The matter prefix is not decoration: `clients.py` authorizes every one of these
through `matter.view` plus `section.{verb}` on the matter's `entities` section,
so the route shape and the authorization agree. The outbox is deliberately
flat, because a lawyer's question is "what is about to go out?" across their
practice, not matter by matter.

Bodies are `StrictModel`, so a field the route does not name is answered `422`
rather than ignored — the house rule, and the reason a seam function that sends
an extra key "just in case" fails loudly.
"""
from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Query
from pydantic import Field

from Backend.authz.guard import principal as current
from Backend.client_comms import clients as clients_service
from Backend.client_comms import consent as consent_service
from Backend.client_comms import updates as updates_service
from Backend.security.models import StrictModel

router = APIRouter(tags=["Client communication"])


# ---------------------------------------------------------------------------
# The client record
# ---------------------------------------------------------------------------

class ClientCreate(StrictModel):
    full_name: str = Field(min_length=1, max_length=200)
    # Both optional individually; the service refuses a client with neither,
    # because a contact nobody can reach is a record, not a recipient.
    email: str | None = Field(default=None, max_length=254)
    phone: str | None = Field(default=None, max_length=32)
    language: str = Field(default="en", max_length=16)
    #: Link to the `matter_entities` row for the same person, when one exists.
    entity_uid: str | None = Field(default=None, max_length=64)


class ClientPatch(StrictModel):
    full_name: str | None = Field(default=None, max_length=200)
    email: str | None = Field(default=None, max_length=254)
    phone: str | None = Field(default=None, max_length=32)
    language: str | None = Field(default=None, max_length=16)


@router.get("/casespace/{matter_uid}/clients")
def list_clients(matter_uid: str):
    """The matter's clients, each with its consent state per channel."""
    current()
    return {"results": clients_service.list_for_matter(matter_uid)}


@router.post("/casespace/{matter_uid}/clients", status_code=201)
def create_client(matter_uid: str, payload: ClientCreate):
    current()
    return clients_service.create(
        matter_uid, full_name=payload.full_name, email=payload.email,
        phone=payload.phone, language=payload.language, entity_uid=payload.entity_uid)


@router.patch("/clients/{client_uid}")
def patch_client(client_uid: str, payload: ClientPatch):
    """Correct a client's details.

    ⚠️ Changing an address withdraws the consent recorded against it: a
    different address is a different recipient, and consent does not travel.
    The response says which fields changed so the screen can say so too.
    """
    current()
    return clients_service.update(
        client_uid, full_name=payload.full_name, email=payload.email,
        phone=payload.phone, language=payload.language)


@router.post("/clients/{client_uid}/archive")
def archive_client(client_uid: str):
    current()
    return clients_service.archive(client_uid)


# ---------------------------------------------------------------------------
# Consent
# ---------------------------------------------------------------------------

class ConsentGrant(StrictModel):
    channels: list[Literal["email", "whatsapp", "sms"]] = Field(min_length=1, max_length=3)
    #: How it was obtained, in the lawyer's own words. Required: a consent
    #: record that cannot say how it was obtained is not evidence of anything.
    method: str = Field(min_length=1, max_length=200)
    evidence_ref: str | None = Field(default=None, max_length=200)


class ConsentWithdraw(StrictModel):
    channels: list[Literal["email", "whatsapp", "sms"]] = Field(min_length=1, max_length=3)
    reason: str | None = Field(default=None, max_length=200)


@router.get("/clients/{client_uid}/consent")
def consent_history(client_uid: str):
    """Every consent row for this client, newest first. The evidentiary view."""
    current()
    return {"results": consent_service.history(client_uid)}


@router.post("/clients/{client_uid}/consent")
def grant_consent(client_uid: str, payload: ConsentGrant):
    """Record that a client agreed to be contacted.

    Refuses `409 no_notice` while no privacy notice is published — consent
    recorded against a blank notice version would look like compliance without
    being it.
    """
    current()
    return consent_service.grant(client_uid, channels=list(payload.channels),
                                 method=payload.method, evidence_ref=payload.evidence_ref)


@router.post("/clients/{client_uid}/consent/withdraw")
def withdraw_consent(client_uid: str, payload: ConsentWithdraw):
    """Record a withdrawal. Takes effect immediately, including mid-hold."""
    current()
    return consent_service.withdraw(client_uid, channels=list(payload.channels),
                                    reason=payload.reason)


# ---------------------------------------------------------------------------
# The outbox
# ---------------------------------------------------------------------------

#: Declared before `/client-updates/{event_uid}`: FastAPI matches in order, and
#: a literal path must win over a parameter that would swallow it.
@router.get("/client-updates/config")
def updates_config():
    """What the screens need to explain themselves, from the server."""
    current()
    return updates_service.config()


@router.get("/client-updates")
def list_updates(matter_uid: str | None = None,
                 state: Literal["pending", "awaiting_approval", "dispatched",
                                "cancelled", "superseded", "blocked"] | None = None,
                 limit: int = Query(default=50, ge=1, le=100),
                 before: int | None = None):
    """The outbox, newest first, cursor-paged.

    Without `matter_uid` the scope is every matter the caller may see, taken
    from `guard.visible_matters` rather than from anything the caller sends.
    """
    current()
    return updates_service.list_updates(matter_uid=matter_uid, state=state,
                                        limit=limit, before=before)


@router.get("/client-updates/{event_uid}")
def get_update(event_uid: str):
    current()
    return updates_service.get_update(event_uid)


class CancelUpdate(StrictModel):
    reason: str | None = Field(default=None, max_length=500)
    #: The version the caller last saw. When given, the cancel refuses rather
    #: than racing a dispatcher that has already claimed the row.
    expected_version: int | None = None


@router.post("/client-updates/{event_uid}/cancel")
def cancel_update(event_uid: str, payload: CancelUpdate | None = None):
    """Stop an update inside its cancellation window.

    Answers `409` when the dispatcher already claimed it, rather than letting
    the caller believe they stopped something that is on its way.
    """
    current()
    return updates_service.cancel_update(
        event_uid,
        reason=payload.reason if payload else None,
        expected_version=payload.expected_version if payload else None)


@router.post("/client-updates/{event_uid}/approve")
def approve_update(event_uid: str):
    """Press send on an update that required a lawyer's confirmation.

    Needs the `client.message` capability, which is mapped to the
    `integrations` plan allowance — so a plan without it refuses as an
    entitlement problem and the message can say which it was.
    """
    current()
    return updates_service.approve_update(event_uid)
