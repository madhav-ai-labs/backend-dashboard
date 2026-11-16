"""A local Razorpay that behaves like the real one.

Not a mock that skips the flow: ids are deterministic, state advances the way
Razorpay's does, and `deliver_webhook` posts a correctly signed, correctly
shaped event to the **real** webhook endpoint — so the signature check, the
event-id uniqueness guard, the out-of-order guard, the amount check and the
entitlement handoff are all exercised by production code with no account and no
network.

It can also be told to fail: `FakeProvider.fail_next(...)` makes the next call
time out or return an error, which is how the retry and reconciliation paths
get tested.
"""
from __future__ import annotations

import hashlib
import json
import threading
from datetime import timedelta
from typing import Any

from Backend.authz import clock
from Backend.billing import signatures
from Backend.billing.provider import (
    FAKE_WEBHOOK_SECRET,
    ProviderError,
    ProviderPayment,
    ProviderRefund,
    ProviderSubscription,
)
from Backend.config import get_settings

_lock = threading.Lock()
#: provider_subscription_id -> the state the fake holds for it
_subscriptions: dict[str, dict[str, Any]] = {}
_payments: dict[str, dict[str, Any]] = {}
#: Set by `fail_next` to make the next provider call fail deliberately.
_failures: list[dict[str, Any]] = []


def _digest(*parts: Any) -> str:
    return hashlib.sha1("|".join(str(p) for p in parts).encode("utf-8")).hexdigest()[:14]


def reset() -> None:
    """Forget everything. Suites call this between scenarios."""
    with _lock:
        _subscriptions.clear()
        _payments.clear()
        _failures.clear()


def fail_next(kind: str = "timeout", *, calls: int = 1) -> None:
    """Make the next `calls` provider calls fail. kind: timeout | error."""
    with _lock:
        for _ in range(calls):
            _failures.append({"kind": kind})


def _maybe_fail() -> None:
    with _lock:
        failure = _failures.pop(0) if _failures else None
    if failure is None:
        return
    if failure["kind"] == "timeout":
        raise ProviderError("The payment provider did not respond in time.", retryable=True)
    raise ProviderError("The payment provider returned an error.", retryable=True, status=502)


class FakeProvider:
    """The provider used whenever RAZORPAY_ENABLED is false."""

    name = "razorpay"

    def __init__(self) -> None:
        self.mode = "test"

    def key_id(self) -> str | None:
        return get_settings().razorpay_key_id or "rzp_test_fake0000000000"

    # -- subscriptions ------------------------------------------------------

    def create_subscription(self, *, provider_plan_id: str, quantity: int, total_count: int,
                            notes: dict[str, Any]) -> ProviderSubscription:
        _maybe_fail()
        # Deterministic in the inputs, so a retried create returns the same
        # subscription instead of a second one — exactly what the real
        # idempotency guarantee has to look like.
        sub_id = f"sub_test_{_digest(provider_plan_id, quantity, notes.get('organization_uid'))}"
        with _lock:
            row = _subscriptions.get(sub_id)
            if row is None:
                row = {"id": sub_id, "status": "created", "quantity": quantity, "paid_count": 0,
                       "plan_id": provider_plan_id, "notes": dict(notes),
                       "current_start": None, "current_end": None}
                _subscriptions[sub_id] = row
        return _as_subscription(row)

    def fetch_subscription(self, provider_subscription_id: str) -> ProviderSubscription:
        _maybe_fail()
        with _lock:
            row = _subscriptions.get(provider_subscription_id)
        if row is None:
            raise ProviderError(f"Unknown subscription {provider_subscription_id}", retryable=False, status=404)
        return _as_subscription(row)

    def cancel_subscription(self, provider_subscription_id: str, *, at_period_end: bool) -> ProviderSubscription:
        _maybe_fail()
        with _lock:
            row = _subscriptions.get(provider_subscription_id)
            if row is None:
                raise ProviderError(f"Unknown subscription {provider_subscription_id}", retryable=False, status=404)
            row["status"] = "cancelled" if not at_period_end else row["status"]
            row["cancel_at_end"] = bool(at_period_end)
        return _as_subscription(row)

    def fetch_payment(self, provider_payment_id: str) -> ProviderPayment:
        _maybe_fail()
        with _lock:
            row = _payments.get(provider_payment_id)
        if row is None:
            raise ProviderError(f"Unknown payment {provider_payment_id}", retryable=False, status=404)
        return ProviderPayment(row["id"], row["status"], int(row["amount_paise"]), row.get("currency", "INR"),
                               row.get("invoice_id"), dict(row))

    def refund_payment(self, provider_payment_id: str, *, amount_paise: int,
                       idempotency_key: str, notes: dict[str, Any]) -> ProviderRefund:
        return _refund_impl(provider_payment_id, amount_paise=amount_paise,
                            idempotency_key=idempotency_key, notes=notes)


def _refund_impl(provider_payment_id: str, *, amount_paise: int, idempotency_key: str,
                 notes: dict[str, Any]) -> ProviderRefund:
    """Return money, the way the real one does — including refusing to.

    Not a stub that always succeeds. It holds the captured amount and what has
    already been returned, so asking for more than is left is refused here as it
    would be by Razorpay, and the same idempotency key twice returns the *same*
    refund rather than a second one.
    """
    _maybe_fail()
    with _lock:
        payment = _payments.get(provider_payment_id)
        if payment is None:
            raise ProviderError(f"Unknown payment {provider_payment_id}", retryable=False, status=404)
        if payment.get("status") not in ("captured", "refunded"):
            raise ProviderError("Only a captured payment can be refunded.", retryable=False, status=400)
        existing = payment.setdefault("refunds", {})
        if idempotency_key in existing:
            # The same request again. One refund, not two — which is the whole
            # purpose of carrying the key.
            held = existing[idempotency_key]
            return ProviderRefund(held["id"], held["status"], int(held["amount_paise"]),
                                  payment.get("currency", "INR"), dict(held))
        returned = sum(int(r["amount_paise"]) for r in existing.values())
        if amount_paise > int(payment["amount_paise"]) - returned:
            raise ProviderError("That is more than is left on the payment.", retryable=False,
                                status=400)
        refund_id = f"rfnd_test_{_digest(provider_payment_id, idempotency_key)}"
        row = {"id": refund_id, "status": "processed", "amount_paise": int(amount_paise),
               "payment_id": provider_payment_id, "notes": dict(notes)}
        existing[idempotency_key] = row
        if returned + amount_paise >= int(payment["amount_paise"]):
            payment["status"] = "refunded"
    return ProviderRefund(refund_id, "processed", int(amount_paise),
                          payment.get("currency", "INR"), dict(row))


def _as_subscription(row: dict[str, Any]) -> ProviderSubscription:
    return ProviderSubscription(row["id"], row["status"], row.get("current_start"), row.get("current_end"),
                                int(row.get("quantity") or 1), int(row.get("paid_count") or 0),
                                row.get("short_url"), dict(row))


# ---------------------------------------------------------------------------
# Driving the fake: what a payment, a renewal or a failure looks like
# ---------------------------------------------------------------------------

def pay(provider_subscription_id: str, *, amount_paise: int, period_days: int = 30) -> dict[str, Any]:
    """Mark the subscription paid and return the event payload for it."""
    now = clock.now()
    with _lock:
        row = _subscriptions.setdefault(provider_subscription_id,
                                        {"id": provider_subscription_id, "status": "created", "quantity": 1,
                                         "paid_count": 0, "notes": {}})
        row["status"] = "active"
        row["paid_count"] = int(row.get("paid_count") or 0) + 1
        row["current_start"] = now
        row["current_end"] = now + timedelta(days=period_days)
        payment_id = f"pay_test_{_digest(provider_subscription_id, row['paid_count'])}"
        _payments[payment_id] = {"id": payment_id, "status": "captured", "amount_paise": amount_paise,
                                 "currency": "INR", "subscription_id": provider_subscription_id}
    return {"payment_id": payment_id, "amount_paise": amount_paise,
            "current_start": row["current_start"], "current_end": row["current_end"]}


def set_status(provider_subscription_id: str, status: str) -> None:
    """Move the provider's own view of a subscription (halted, cancelled, …)."""
    with _lock:
        row = _subscriptions.setdefault(provider_subscription_id,
                                        {"id": provider_subscription_id, "quantity": 1, "paid_count": 0,
                                         "notes": {}})
        row["status"] = status


def event_payload(event_type: str, provider_subscription_id: str, *, amount_paise: int | None = None,
                  payment_id: str | None = None, notes: dict[str, Any] | None = None) -> dict[str, Any]:
    """A payload shaped like Razorpay's, for the event types we subscribe to."""
    with _lock:
        row = dict(_subscriptions.get(provider_subscription_id) or {"id": provider_subscription_id})
    entity: dict[str, Any] = {
        "id": provider_subscription_id,
        "status": row.get("status") or "active",
        "quantity": int(row.get("quantity") or 1),
        "paid_count": int(row.get("paid_count") or 0),
        "notes": notes if notes is not None else dict(row.get("notes") or {}),
    }
    for key in ("current_start", "current_end"):
        value = row.get(key)
        entity[key] = int(value.timestamp()) if value is not None else None
    payload: dict[str, Any] = {"event": event_type, "payload": {"subscription": {"entity": entity}}}
    if amount_paise is not None:
        payload["payload"]["payment"] = {"entity": {
            "id": payment_id or f"pay_test_{_digest(provider_subscription_id, amount_paise)}",
            "status": "captured" if event_type != "payment.failed" else "failed",
            "amount": int(amount_paise), "currency": "INR",
            "subscription_id": provider_subscription_id,
        }}
    return payload


def signed(payload: dict[str, Any]) -> tuple[bytes, str]:
    """(body, signature) exactly as the provider would send them."""
    body = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    secret = get_settings().razorpay_webhook_secret or FAKE_WEBHOOK_SECRET
    return body, signatures.sign(secret, body)
