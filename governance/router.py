"""Approvals — the second person's door.

    GET    /platform/approvals                  the inbox
    GET    /platform/approvals/{uid}            one request, with what it would do
    POST   /platform/approvals/{uid}/decide     approve or reject it
    POST   /platform/approvals/{uid}/cancel     withdraw your own

## Why this file exists

Eight capabilities require a second person before they take effect
(`registry.PLATFORM_NEEDS_APPROVAL`): suspending an account, transferring
ownership of a firm, changing an organization's lifecycle, closing a privacy
request, verifying a backup, changing AI configuration, running an automation,
and managing staff. `governance/approvals.py` has raised, stored and matched
those requests since the first stage of this work.

Nothing could answer them. `approvals.decide()` existed and no route reached
it, so every one of those eight actions stopped at "awaiting approval" and
stayed there. The machinery was complete and the workflow was a dead end.

## Deciding needs more than the power to decide

`platform.approvals.decide` is not enough on its own, and this route checks two
things rather than one. An approver must also hold **the capability the action
itself needs** — otherwise a general approver could wave through a staff change
or a refund they could not perform, which turns a reviewing permission into a
superset of every permission it reviews.

Where that capability also requires step-up, deciding requires step-up too.
Separation of duties is defeated if one stolen session can both raise a request
and approve it from a second account; asking the approver to prove they are
present is what stops that. A lighter action's approval does not ask.

## Seeing is narrower than listing

You can always see what you raised. You see somebody else's request only if you
could decide it — an approver cannot weigh an action they cannot read, and
everybody else has no reason to read the payload at all.
"""
from __future__ import annotations

from fastapi import APIRouter, HTTPException, Query
from pydantic import Field

from Backend.authz import guard, registry
from Backend.governance import approvals
from Backend.security import stepup
from Backend.security.models import StrictModel

router = APIRouter(prefix="/platform/approvals", tags=["Platform approvals"])


def _current():
    return guard.principal()


def _may_decide(actor) -> bool:
    """Whether this person holds the reviewing capability at all."""
    from Backend.authz import engine

    return engine.authorize_capability(actor, "platform.approvals.decide").allowed


def _load(uid: str) -> dict:
    row = approvals.detail(uid)
    if row is None:
        raise HTTPException(status_code=404, detail="No such approval request.")
    return row


@router.get("")
def inbox(status: str | None = Query(default=None, max_length=20),
          mine_only: bool = Query(default=False),
          limit: int = Query(50, ge=1, le=200)):
    """What is waiting, and what you raised.

    Someone who can decide sees the queue. Someone who cannot sees only their
    own requests, because the status of an action they started is theirs to
    follow — they just cannot answer it.
    """
    guard.require_capability("platform.admin.view")
    actor = _current()
    decider = _may_decide(actor)
    rows = approvals.listing(status=status, limit=limit,
                             mine_as=actor.user_id if (mine_only or not decider) else None)
    return {
        "results": rows,
        "configured": approvals.available(),
        "can_decide": decider,
        "scope": "everything open" if (decider and not mine_only) else "requests you raised",
        "needs_approval": sorted(registry.PLATFORM_NEEDS_APPROVAL),
    }


@router.get("/{uid}")
def one(uid: str):
    """One request, including the payload it would run.

    The payload carries no customer content — a target is an opaque id — but it
    is still the description of an action, so it is shown to the person who
    raised it and to people who could decide it, and to nobody else.
    """
    guard.require_capability("platform.admin.view")
    actor = _current()
    row = _load(uid)
    if row.get("requested_by") != actor.user_id and not _may_decide(actor):
        raise HTTPException(status_code=403,
                            detail="You did not raise this request and cannot decide it.")
    return row


class Decision(StrictModel):
    approve: bool
    #: Required when rejecting, and worth writing when approving: the audit
    #: trail is read by people who were not in the room.
    reason: str | None = Field(default=None, max_length=1000)
    #: Only where the underlying capability requires step-up.
    password: str | None = Field(default=None, max_length=200)
    totp: str | None = Field(default=None, max_length=12)


@router.post("/{uid}/decide")
def decide(uid: str, payload: Decision):
    """Approve or reject somebody else's request.

    Three gates, in this order: the reviewing capability, the capability the
    action itself needs, and — where that capability demands it — proof that
    the approver is present. `approvals.decide` then enforces the part a route
    cannot see: that the decider is not the requester, and that the request is
    still open and unexpired.
    """
    guard.require_capability("platform.approvals.decide")
    actor = _current()
    row = _load(uid)

    capability = row.get("capability") or ""
    if capability not in registry.PLATFORM_CAPABILITIES:
        # The capability is read back from a row, so it is checked against the
        # registry rather than trusted. A request naming something that is not
        # a platform capability cannot be decided at all: the second gate below
        # would be meaningless, and a decision that skips it is the whole
        # escalation this route is built to prevent.
        raise HTTPException(
            status_code=409,
            detail="That request names a capability this deployment does not recognise.")
    # The approver must be able to do the thing, not merely to approve things.
    # Without this, a reviewing permission silently contains every permission
    # it reviews.
    guard.require_capability(capability)
    if capability in registry.PLATFORM_STEP_UP:
        stepup.require(actor, capability, password=payload.password, totp=payload.totp)

    return approvals.decide(actor, uid, approve=payload.approve, reason=payload.reason)


class Withdrawal(StrictModel):
    reason: str | None = Field(default=None, max_length=1000)


@router.post("/{uid}/cancel")
def cancel(uid: str, payload: Withdrawal | None = None):
    """Withdraw a request you raised. The engine refuses anyone else's."""
    guard.require_capability("platform.admin.view")
    return approvals.cancel(_current(), uid)
