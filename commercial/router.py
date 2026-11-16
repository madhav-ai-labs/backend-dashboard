"""The commercial record and the two decisions that move value — staff only.

    GET    /platform/commercial                          what is on what
    GET    /platform/commercial/subscriptions            one row per subscription
    GET    /platform/commercial/organizations/{uid}       one workspace's record

    GET    /platform/commercial/payments/{id}/refundable  how much is left to return
    GET    /platform/commercial/refunds                   refunds, by status
    GET    /platform/commercial/refunds/{uid}              one, with every step
    POST   /platform/commercial/refunds                    ask for one
    POST   /platform/commercial/refunds/{uid}/decision      agree or refuse — never your own
    POST   /platform/commercial/refunds/{uid}/retry         resend an approved one
    DELETE /platform/commercial/refunds/{uid}               withdraw your own request

    GET    /platform/commercial/grants                     complimentary access
    POST   /platform/commercial/grants                     grant it, bounded
    POST   /platform/commercial/grants/{uid}/revoke         end it early

## What is not here, and where it already lives

The plan catalogue and its versions, and the enterprise contracts, are
`/platform/plans` and `/platform/contracts` in `provisioning/router.py`.
Reconciliation is `POST /billing/platform/reconcile`. All three predate this
package and work; adding second routes for them would mean two front doors to
one service.

## Amounts are paise, in and out

`amount_paise` is an integer everywhere: in the request body, in the database,
in the provider call and in every total reported back. There is no rupee field,
no decimal and no float anywhere in this package. A screen formats; a service
that formats has already lost a rupee somewhere.
"""
from __future__ import annotations

from fastapi import APIRouter, HTTPException, Query
from pydantic import Field

from Backend.authz import guard
from Backend.commercial import grants, reads, refunds
from Backend.governance import sensitive
from Backend.security.models import StrictModel

router = APIRouter(prefix="/platform/commercial", tags=["Platform commercial"])

REASON = Field(min_length=20, max_length=1000)


def _current():
    return guard.principal()


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------

@router.get("")
def overview():
    """What is on what, what is waiting, and which provider is actually live.

    `provider.real_provider_enabled` is false on a deployment running the
    development provider, and every payment and refund carries its own `mode`.
    A deployment taking no real money must never read like one that is.
    """
    guard.require_capability("platform.billing.read")
    return reads.overview()


@router.get("/subscriptions")
def list_subscriptions(status: str | None = Query(default=None, max_length=32),
                       plan_code: str | None = Query(default=None, max_length=64),
                       limit: int = Query(50, ge=1, le=200),
                       after_id: int | None = Query(default=None, ge=1)):
    guard.require_capability("platform.billing.read")
    return reads.subscriptions(status=status, plan_code=plan_code, limit=limit, after_id=after_id)


@router.get("/organizations/{org_uid}")
def organization_record(org_uid: str):
    """One workspace's commercial record: entitlement and its history, seats,
    subscriptions, payments, refunds and any complimentary access.

    Not one matter, document or client name. A commercial record answers a
    billing question; it is not a way to see what a firm is working on.
    """
    guard.require_capability("platform.billing.read")
    found = reads.organization(org_uid)
    if found is None:
        raise HTTPException(status_code=404, detail={"code": "not_found",
                                                     "message": "No such organization."})
    return found


# ---------------------------------------------------------------------------
# Refunds
# ---------------------------------------------------------------------------

@router.get("/payments/{provider_payment_id}/refundable")
def refundable(provider_payment_id: str):
    """How much of a payment could still be returned.

    A figure to show somebody. The figure that *decides* is counted again under
    an advisory lock when a refund is actually requested, so two people reading
    this at once cannot both be approved for the whole payment.
    """
    guard.require_capability("platform.billing.read")
    return refunds.remaining(provider_payment_id)


@router.get("/refunds")
def list_refunds(status: str | None = Query(default=None, max_length=32),
                 organization: str | None = Query(default=None, max_length=64),
                 limit: int = Query(50, ge=1, le=200)):
    guard.require_capability("platform.billing.read")
    return {"results": refunds.listing(status=status, organization_uid=organization, limit=limit),
            "configured": refunds.available(),
            "requirements": {
                "request": sensitive.requirements("platform.refund.request"),
                "decide": sensitive.requirements("platform.refund.approve"),
            }}


@router.get("/refunds/{uid}")
def refund_detail(uid: str):
    guard.require_capability("platform.billing.read")
    found = refunds.detail(uid)
    if found is None:
        raise HTTPException(status_code=404, detail={"code": "not_found",
                                                     "message": "No such refund."})
    return found


class RefundRequest(StrictModel):
    provider_payment_id: str = Field(min_length=3, max_length=120)
    #: Paise. An integer, because that is what the provider works in and what
    #: the payment stores. There is deliberately no rupee field to round.
    amount_paise: int = Field(ge=1, le=10_000_000_00)
    reason: str = REASON


@router.post("/refunds", status_code=201)
def ask_for_refund(payload: RefundRequest):
    """Ask for money to be returned. Nothing moves until a different person agrees."""
    return refunds.request(_current(), provider_payment_id=payload.provider_payment_id,
                           amount_paise=payload.amount_paise, reason=payload.reason)


class RefundDecision(StrictModel):
    approve: bool
    reason: str = REASON
    password: str | None = Field(default=None, max_length=512)
    totp: str | None = Field(default=None, max_length=12)


@router.post("/refunds/{uid}/decision")
def decide_refund(uid: str, payload: RefundDecision):
    """Agree to a refund, or refuse it. Never one you asked for yourself.

    An approval goes straight on to the provider. If the provider does not
    answer, the refund is left `processing` and says so: it is not retried on
    its own, because the money may have moved and the only thing worse than an
    unresolved refund is two.
    """
    return refunds.decide(_current(), uid, approve=payload.approve, reason=payload.reason,
                          password=payload.password, totp=payload.totp)


@router.post("/refunds/{uid}/retry")
def retry_refund(uid: str):
    """Send an approved refund that has not reached the provider yet.

    Carries the refund's own idempotency key, so this asks for the same refund
    rather than a second one. A refund already `processing` is refused: check it
    with the provider first.
    """
    guard.require_capability("platform.refund.approve")
    return {"uid": uid, **refunds.execute(uid)}


@router.delete("/refunds/{uid}")
def withdraw_refund(uid: str, reason: str = Query(..., min_length=20, max_length=1000)):
    """Withdraw your own undecided request. Somebody else doing it would be a
    decision, and a decision is the other capability."""
    guard.require_capability("platform.refund.request")
    return refunds.cancel(_current(), uid, reason=reason)


# ---------------------------------------------------------------------------
# Complimentary access
# ---------------------------------------------------------------------------

@router.get("/grants")
def list_grants(live_only: bool = Query(default=False),
                organization: str | None = Query(default=None, max_length=64),
                limit: int = Query(50, ge=1, le=200)):
    """Complimentary access, past and present.

    `overdue` is the one that matters operationally: a grant whose date has
    passed and whose plan has not been put back yet. It is the only state in
    which a customer has access they are no longer entitled to, and it is the
    measure of whether the maintenance pass is running.
    """
    guard.require_capability("platform.billing.read")
    return {"results": grants.listing(live_only=live_only, organization_uid=organization,
                                      limit=limit),
            "overdue": grants.overdue(),
            "configured": grants.available(),
            "requirements": sensitive.requirements("platform.grants.manage")}


class ComplimentaryGrant(StrictModel):
    organization_uid: str = Field(min_length=8, max_length=64)
    plan_code: str = Field(min_length=1, max_length=64)
    #: Always bounded. Indefinite free access is not something this can express:
    #: somebody would have to renew it, which is the point.
    days: int = Field(ge=1, le=365)
    reason: str = REASON
    password: str | None = Field(default=None, max_length=512)
    totp: str | None = Field(default=None, max_length=12)


@router.post("/grants", status_code=201)
def create_grant(payload: ComplimentaryGrant):
    """Put a workspace on a plan it is not paying for, until a date.

    The entitlement goes through `authz/entitlements.py::apply` like every other
    plan change, so it is one version in the same immutable history. What is
    recorded here is the decision and what to put back.
    """
    return grants.grant(_current(), payload.organization_uid, plan_code=payload.plan_code,
                        days=payload.days, reason=payload.reason,
                        password=payload.password, totp=payload.totp)


class GrantRevocation(StrictModel):
    reason: str = REASON
    password: str | None = Field(default=None, max_length=512)
    totp: str | None = Field(default=None, max_length=12)


@router.post("/grants/{uid}/revoke")
def revoke_grant(uid: str, payload: GrantRevocation):
    """End free access early and put the previous plan back — unless something
    has changed the entitlement since, in which case that is more current than
    this decision and the response says `superseded`."""
    return grants.revoke(_current(), uid, reason=payload.reason,
                         password=payload.password, totp=payload.totp)
