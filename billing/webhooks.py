"""The provider's webhook: the only thing that turns a payment into access.

This endpoint has no session and cannot have one. Its authentication is the
HMAC signature over the raw body, and its safety against replay is the
uniqueness of the provider's event id in the database. So the order below is
not stylistic — each step exists to close one failure:

 1. read the RAW bytes (a signature over re-serialized JSON proves nothing)
 2. verify the HMAC in constant time; a missing secret is a refusal, not a pass
 3. insert the event id `ON CONFLICT DO NOTHING` — no row means a duplicate
    delivery, answered 200 with nothing done
 4. take an advisory lock on the subscription, so concurrent events for one
    subscription serialize
 5. resolve the subscription from OUR table — a webhook never creates one, so
    an event from another environment cannot materialise a subscription
 6. refuse an event older than the newest one applied (out-of-order delivery)
 7. check the amount against the plan's own price × quantity
 8. take the organization from OUR row, never from the payload's notes
 9. apply the transition, record the payment, re-derive the entitlement, audit
    and notify — all in ONE transaction
10. mark the event processed and commit

Any exception rolls the whole thing back, including the event insert, so the
provider's retry reprocesses cleanly rather than finding the id already taken
and skipping it.
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from typing import Any

from Backend.authz import clock
from Backend.billing import provider as provider_mod, service, signatures
from Backend.db import as_jsonb, db_cursor, fetch_one

log = logging.getLogger("madhav.billing.webhook")

#: The events we act on. Anything else is stored and ignored — recording an
#: unknown event is how we find out the provider's vocabulary changed, and
#: acting on one we do not understand is how state gets corrupted.
#: Provider timestamps are second-resolution, so two events in the same second
#: carry the same stamp. The ordering guard therefore allows a second of slack:
#: without it a legitimate event could be discarded as "older" than one applied
#: a few hundred milliseconds earlier.
from datetime import timedelta as _timedelta  # noqa: E402

STALE_TOLERANCE = _timedelta(seconds=1)

HANDLED = {
    "subscription.authenticated", "subscription.activated", "subscription.charged",
    "subscription.pending", "subscription.halted", "subscription.cancelled",
    "subscription.completed", "subscription.paused", "subscription.resumed",
    "payment.captured", "payment.failed", "invoice.paid",
}


class WebhookRefused(Exception):
    """The request is not a verifiable webhook. The caller answers with a bare
    status code: no detail, because the only thing on the other end that should
    care is the provider."""

    def __init__(self, status: int, reason: str):
        super().__init__(reason)
        self.status = status
        self.reason = reason


def _ts(value: Any) -> datetime | None:
    if value in (None, 0, ""):
        return None
    try:
        return datetime.fromtimestamp(int(value), tz=timezone.utc)
    except (TypeError, ValueError, OSError):
        return None


def handle(raw: bytes, *, signature: str | None, event_id: str | None) -> dict[str, Any]:
    """Process one webhook delivery. Returns an outcome for the response body."""
    secret = provider_mod.webhook_secret()
    if not secret:
        # Never "accept anyway". Without a secret there is no way to tell the
        # provider from anyone else who found the URL.
        raise WebhookRefused(503, "no_webhook_secret")
    try:
        signatures.verify(secret, raw, signature)
    except signatures.SignatureError:
        raise WebhookRefused(400, "bad_signature") from None

    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise WebhookRefused(400, "unreadable") from None
    if not isinstance(payload, dict):
        raise WebhookRefused(400, "unreadable")

    event_type = str(payload.get("event") or "")
    mode = provider_mod.mode()
    # The provider's event id when it sends one; otherwise the body's own
    # digest, which is just as good a replay key for an identical delivery.
    import hashlib

    identifier = (event_id or "").strip() or f"sha256:{hashlib.sha256(raw).hexdigest()}"

    entity = ((payload.get("payload") or {}).get("subscription") or {}).get("entity") or {}
    payment = ((payload.get("payload") or {}).get("payment") or {}).get("entity") or {}
    provider_subscription_id = (entity.get("id")
                                or payment.get("subscription_id")
                                or (((payload.get("payload") or {}).get("invoice") or {})
                                    .get("entity") or {}).get("subscription_id"))
    event_at = _ts(payload.get("created_at")) or clock.now()

    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            INSERT INTO billing_events (provider, mode, provider_event_id, event_type, payload,
                                        signature_verified, provider_event_at)
            VALUES ('razorpay', %s, %s, %s, %s, true, %s)
            ON CONFLICT (provider, mode, provider_event_id) DO NOTHING
            RETURNING id
            """,
            [mode, identifier, event_type, as_jsonb(payload), event_at],
        )
        inserted = cur.fetchone()
        if inserted is None:
            # A duplicate delivery. The database guarantees this, so it is not
            # a check that a concurrent request can race past.
            return {"outcome": "ignored_duplicate", "event": event_type}
        event_row_id = int(inserted["id"])

        def finish(outcome: str, **extra: Any) -> dict[str, Any]:
            cur.execute("UPDATE billing_events SET processed_at = NOW(), outcome = %s, subscription_id = %s "
                        "WHERE id = %s", [outcome, extra.get("subscription_id"), event_row_id])
            return {"outcome": outcome, "event": event_type, **{k: v for k, v in extra.items()
                                                                if k != "subscription_id"}}

        if event_type not in HANDLED:
            return finish("ignored_unknown")
        if not provider_subscription_id:
            return finish("ignored_unknown")

        cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s))",
                    [f"billing:sub:{provider_subscription_id}"])
        sub = fetch_one(
            f"SELECT {service._SUB_COLS} FROM billing_subscriptions "
            f"WHERE provider = 'razorpay' AND mode = %s AND provider_subscription_id = %s",
            [mode, provider_subscription_id])
        if sub is None:
            # Not ours: another environment, or an event for a subscription we
            # never created. A webhook must never bring one into existence.
            return finish("ignored_unknown")
        sub = dict(sub)
        org_id = int(sub["organization_id"])

        # Out of order: an event older than the newest one applied changes
        # nothing, so a late `activated` cannot undo a `cancelled`.
        previous_event_at = sub.get("provider_event_at")
        if previous_event_at is not None and event_at < previous_event_at - STALE_TOLERANCE:
            return finish("ignored_stale", subscription_id=sub["id"])

        # The organization comes from our row. A disagreeing `notes` is
        # recorded and refused — it is the shape a "pay for my own account,
        # activate someone else's" attempt would take.
        notes_org = (entity.get("notes") or {}).get("organization_uid")
        if notes_org and sub.get("uid") and notes_org != _org_uid(org_id):
            _audit_refusal(cur, sub, "BILLING_IDENTITY_MISMATCH",
                           f"the event names organization {notes_org}")
            return finish("identity_mismatch", subscription_id=sub["id"])

        # The amount must be the plan's own price for this quantity.
        if payment and event_type in ("payment.captured", "subscription.charged", "invoice.paid"):
            expected = _expected_amount(sub)
            amount = int(payment.get("amount") or 0)
            currency = str(payment.get("currency") or "INR")
            if expected is not None and (amount != expected or currency != _expected_currency(sub)):
                _audit_refusal(cur, sub, "BILLING_AMOUNT_MISMATCH",
                               f"expected {expected} {_expected_currency(sub)}, saw {amount} {currency}")
                return finish("amount_mismatch", subscription_id=sub["id"])

        applied = None
        if event_type == "payment.failed":
            applied = service.apply_provider_state(cur, sub, provider_status="pending", event_at=event_at,
                                                   reason="a payment failed")
        else:
            provider_status = str(entity.get("status") or "").strip().lower()
            if event_type == "subscription.activated" and not provider_status:
                provider_status = "active"
            applied = service.apply_provider_state(
                cur, sub, provider_status=provider_status,
                period_start=_ts(entity.get("current_start")), period_end=_ts(entity.get("current_end")),
                quantity=int(entity["quantity"]) if entity.get("quantity") else None,
                event_at=event_at, reason=f"provider event {event_type}")

        if payment:
            cur.execute(
                """
                INSERT INTO billing_payments (subscription_id, organization_id, provider, mode,
                                              provider_payment_id, provider_invoice_id, amount_paise,
                                              currency, status, paid_at)
                VALUES (%s, %s, 'razorpay', %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (provider, mode, provider_payment_id) DO NOTHING
                """,
                [sub["id"], org_id, mode, payment.get("id"),
                 payment.get("invoice_id"), int(payment.get("amount") or 0),
                 str(payment.get("currency") or "INR"),
                 "captured" if event_type != "payment.failed" else "failed",
                 event_at if event_type != "payment.failed" else None],
            )
        _notify(cur, org_id, event_type, sub)
        return finish("applied" if applied else "ignored_unknown",
                      subscription_id=sub["id"], status=(applied or {}).get("status"))


def _org_uid(org_id: int) -> str | None:
    row = fetch_one("SELECT org_uid::text AS uid FROM organizations WHERE id = %s", [org_id])
    return row["uid"] if row else None


def _expected_amount(sub: dict[str, Any]) -> int | None:
    row = fetch_one("SELECT amount_paise, per_seat FROM plan_versions WHERE id = %s", [sub["plan_version_id"]])
    if not row:
        return None
    amount = int(row["amount_paise"])
    if amount == 0:
        return None                      # a free plan has nothing to compare
    return amount * int(sub.get("quantity") or 1) if row["per_seat"] else amount


def _expected_currency(sub: dict[str, Any]) -> str:
    row = fetch_one("SELECT currency FROM plan_versions WHERE id = %s", [sub["plan_version_id"]])
    return (row or {}).get("currency") or "INR"


def _audit_refusal(cur, sub: dict[str, Any], event: str, detail: str) -> None:
    from Backend.authz import audit as authz_audit

    authz_audit.change(cur, None, event, organization_id=int(sub["organization_id"]),
                       resource_type="subscription", resource_id=str(sub["uid"]), action="org.manage",
                       reason=detail, new={"refused": True})


def _notify(cur, org_id: int, event_type: str, sub: dict[str, Any]) -> None:
    """Tell the workspace's owners what happened to their subscription.

    Through `notifications/security.py`, so a billing notice is subject to the
    same rule as a security one: a kind, a link, and nothing about the
    customer's matters.
    """
    kinds = {
        "subscription.activated": "subscription_activated",
        "subscription.charged": "subscription_renewed",
        "payment.failed": "payment_failed",
        "subscription.halted": "subscription_suspended",
        "subscription.cancelled": "subscription_cancelled",
    }
    kind = kinds.get(event_type)
    if kind is None:
        return
    from Backend.notifications.security import notify_security

    notify_security(cur, kind, organization_id=org_id, entity_type="billing_subscription",
                    entity_uid=str(sub["uid"]))
