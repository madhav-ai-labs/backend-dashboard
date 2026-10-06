"""Billing endpoints.

    GET    /billing/plans                      the plans this caller could choose
    GET    /billing/state                      plan, subscription, seats, payments
    POST   /billing/subscriptions              start one (server picks the price)
    GET    /billing/checkout/{uid}             what the browser needs (key id only)
    POST   /billing/subscriptions/{uid}/verify an honest immediate answer; grants nothing
    POST   /billing/subscriptions/{uid}/cancel
    POST   /billing/subscriptions/{uid}/seats
    POST   /billing/enterprise-enquiries       "talk to us" — no pricing shown
    POST   /billing/webhooks/razorpay          unauthenticated, HMAC-verified
    POST   /billing/test/pay/{uid}             platform staff, only without a real provider

Nothing here trusts the client for a price, a plan's contents, a seat count or
a payment outcome. The amount is computed from the catalogue, and access
changes only when the provider's signed webhook says so.
"""
from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, Field

from Backend.authz import guard
from Backend.billing import provider as provider_mod, reconcile, service, webhooks
from Backend.billing.service import BillingError
from Backend.security.models import StrictModel

router = APIRouter(prefix="/billing", tags=["Billing"])


class StartSubscription(StrictModel):
    plan_code: str = Field(..., min_length=1, max_length=64)
    # A per-seat plan's quantity. Validated against the plan's minimum; a plan
    # that is not per-seat ignores it entirely.
    quantity: int = Field(1, ge=1, le=1000)


class VerifyPayment(StrictModel):
    razorpay_payment_id: str | None = Field(None, max_length=120)
    razorpay_subscription_id: str | None = Field(None, max_length=120)
    razorpay_signature: str | None = Field(None, max_length=256)


class CancelSubscription(StrictModel):
    at_period_end: bool = True
    reason: str | None = Field(None, max_length=500)


class SetSeats(StrictModel):
    quantity: int = Field(..., ge=1, le=1000)


class EnterpriseEnquiry(StrictModel):
    organization_name: str = Field(..., min_length=2, max_length=200)
    email: str = Field(..., min_length=3, max_length=254)
    contact_name: str = Field("", max_length=200)
    phone: str = Field("", max_length=40)
    seats_estimate: int | None = Field(None, ge=1, le=100000)
    message: str = Field("", max_length=2000)


@router.get("/plans")
def plans(request: Request):
    """The plans this caller could subscribe to.

    Authenticated: prices are commercial information, and the spec is explicit
    that they are not shown to anonymous visitors. Provider identifiers are
    never included.
    """
    p = guard.require_active_principal()
    return {"results": service.available_plans(p)}


@router.get("/state")
def state():
    return service.state(guard.principal())


@router.post("/subscriptions", status_code=201)
def start(payload: StartSubscription):
    return service.start_subscription(guard.principal(), plan_code=payload.plan_code, quantity=payload.quantity)


@router.get("/checkout/{uid}")
def checkout(uid: str):
    return service.checkout(guard.principal(), uid)


@router.post("/subscriptions/{uid}/verify")
def verify(uid: str, payload: VerifyPayment):
    return service.verify(guard.principal(), uid, payment_id=payload.razorpay_payment_id,
                          subscription_id=payload.razorpay_subscription_id,
                          signature=payload.razorpay_signature)


@router.post("/subscriptions/{uid}/cancel")
def cancel(uid: str, payload: CancelSubscription):
    return service.cancel(guard.principal(), uid, at_period_end=payload.at_period_end, reason=payload.reason)


@router.post("/subscriptions/{uid}/seats")
def seats(uid: str, payload: SetSeats):
    return service.set_quantity(guard.principal(), uid, payload.quantity)


@router.post("/enterprise-enquiries", status_code=201)
def enterprise_enquiry(payload: EnterpriseEnquiry):
    """An in-app request to talk about Enterprise.

    Signed in, because this is where a firm asks — and because an open form
    would be a spam target. No pricing is returned: enterprise terms are
    negotiated, and the platform console is where staff answer.
    """
    from Backend.db import db_cursor

    p = guard.require_active_principal()
    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            INSERT INTO enterprise_enquiries (organization_name, contact_name, email, phone, seats_estimate,
                                              message, requested_by, organization_id)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            RETURNING enquiry_uid::text AS uid, created_at
            """,
            [payload.organization_name.strip(), payload.contact_name.strip(), payload.email.strip().lower(),
             payload.phone.strip(), payload.seats_estimate, payload.message.strip(), p.user_id,
             p.context.id if p.context else None],
        )
        row = dict(cur.fetchone())
    return {"uid": row["uid"], "status": "new",
            "message": "Thank you — the Madhav.ai team will be in touch."}


@router.post("/webhooks/razorpay")
async def razorpay_webhook(request: Request, response: Response):
    """The provider's webhook. Unauthenticated by necessity, HMAC by design.

    Returns a bare status code and a one-word outcome: no detail, no echo of
    the payload, nothing that would make this a useful oracle for anyone who
    found the URL. A 5xx is deliberate on failure — the provider retries, and
    the whole transaction (including the event record) has rolled back, so the
    retry reprocesses cleanly.
    """
    raw = await request.body()
    try:
        outcome = webhooks.handle(
            raw,
            signature=request.headers.get("x-razorpay-signature"),
            event_id=request.headers.get("x-razorpay-event-id"),
        )
    except webhooks.WebhookRefused as refused:
        response.status_code = refused.status
        return {"status": refused.reason}
    except Exception:
        # Logged by the handler; the body says nothing.
        response.status_code = 500
        return {"status": "error"}
    return {"status": outcome["outcome"]}


@router.post("/test/pay/{uid}")
def test_pay(uid: str):
    """Simulate a successful payment. Development only.

    Refuses outright when a real provider is configured, so it cannot become a
    way to grant a paid plan in production. It drives the **real** webhook
    endpoint with a correctly signed, correctly shaped event, so what it
    exercises is the production path.
    """
    import json

    from fastapi.testclient import TestClient

    from Backend.billing import fake_provider

    if provider_mod.enabled():
        raise HTTPException(status_code=404, detail="Not found.")
    guard.require_capability("platform.commercial.manage")
    p = guard.principal()
    sub = service.subscription_by_uid(int(p.context.id), uid) if p.context else None
    if sub is None or not sub.get("provider_subscription_id"):
        raise HTTPException(status_code=404, detail="Not found.")
    amount = service.checkout(p, uid)["amount_paise"]
    paid = fake_provider.pay(sub["provider_subscription_id"], amount_paise=amount)
    payload = fake_provider.event_payload("subscription.charged", sub["provider_subscription_id"],
                                          amount_paise=amount, payment_id=paid["payment_id"])
    body, signature = fake_provider.signed(payload)
    from Backend.main import app

    with TestClient(app) as client:
        result = client.post("/billing/webhooks/razorpay", content=body,
                             headers={"x-razorpay-signature": signature,
                                      "x-razorpay-event-id": f"evt_test_{paid['payment_id']}",
                                      "content-type": "application/json"})
    return {"delivered": result.status_code, "outcome": result.json(), "amount_paise": amount,
            "payload_event": json.loads(body.decode("utf-8"))["event"]}


@router.post("/platform/reconcile")
def platform_reconcile():
    """Ask the provider about every live subscription and apply any difference."""
    guard.require_capability("platform.commercial.manage")
    return reconcile.run()


def billing_error_handler(_request: Request, exc: BillingError):
    from fastapi.responses import JSONResponse

    return JSONResponse(status_code=exc.status, content={"detail": {"code": exc.code, "message": exc.message}})
