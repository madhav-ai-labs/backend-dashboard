"""HMAC verification for payments and webhooks.

Two different signatures, both HMAC-SHA256 with the same family of secrets:

* **Checkout**: `order_id|payment_id` signed with the API key secret. Proves the
  browser's success callback came from Razorpay — which is useful for showing
  an immediate answer, and is still never what grants anything.
* **Webhook**: the raw request body signed with the webhook secret. This is the
  authentication for an endpoint that has no session, so it is computed over
  the bytes as received, before any JSON parsing, and compared in constant
  time.

A missing secret is a refusal, never a pass. An endpoint that accepts unsigned
webhooks "because the secret is not configured yet" is an endpoint anyone can
use to grant themselves a subscription.
"""
from __future__ import annotations

import hashlib
import hmac


class SignatureError(Exception):
    """The signature did not verify, or no secret is configured to verify it with."""


def sign(secret: str, message: bytes) -> str:
    return hmac.new(secret.encode("utf-8"), message, hashlib.sha256).hexdigest()


def verify(secret: str | None, message: bytes, provided: str | None) -> None:
    """Raise unless `provided` is the signature of `message` under `secret`."""
    if not secret:
        raise SignatureError("No signing secret is configured.")
    if not provided:
        raise SignatureError("No signature was provided.")
    expected = sign(secret, message)
    if not hmac.compare_digest(expected, provided.strip()):
        raise SignatureError("The signature did not verify.")


def verify_payment(secret: str | None, *, order_id: str, payment_id: str, provided: str | None) -> None:
    """Razorpay's checkout signature: HMAC over "order_id|payment_id"."""
    verify(secret, f"{order_id}|{payment_id}".encode("utf-8"), provided)


def verify_subscription_payment(secret: str | None, *, subscription_id: str, payment_id: str,
                                provided: str | None) -> None:
    """The subscription variant: HMAC over "payment_id|subscription_id"."""
    verify(secret, f"{payment_id}|{subscription_id}".encode("utf-8"), provided)
