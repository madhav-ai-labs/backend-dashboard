"""The payment provider seam.

    get_provider()  -> PaymentProvider      (fake unless RAZORPAY_ENABLED)

One interface, two implementations: `razorpay_client.RazorpayProvider` in
production and `fake_provider.FakeProvider` for development and the test
suite. The fake is not a stub around the flow — it models the behaviour that
actually matters (ids, signatures, subscription states, webhook delivery,
duplicate and out-of-order events, timeouts and provider failures), and the
webhook it delivers goes to the real endpoint, so the signature check, the
event-id store, the ordering guard and the entitlement handoff are all
exercised by the same code that runs in production.

Switching to Razorpay is configuration: `RAZORPAY_ENABLED=true`,
`RAZORPAY_MODE=test|live`, `RAZORPAY_KEY_ID`, `RAZORPAY_KEY_SECRET`,
`RAZORPAY_WEBHOOK_SECRET`.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol

from Backend.config import get_settings


class ProviderError(Exception):
    """The provider could not be reached, or refused the request."""

    def __init__(self, message: str, *, retryable: bool = True, status: int | None = None):
        super().__init__(message)
        self.retryable = retryable
        self.status = status


@dataclass
class ProviderSubscription:
    """What a provider tells us about a subscription. Deliberately small: only
    the fields a decision is ever made from."""
    id: str
    status: str
    current_start: Any | None = None
    current_end: Any | None = None
    quantity: int = 1
    paid_count: int = 0
    short_url: str | None = None
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass
class ProviderPayment:
    id: str
    status: str
    amount_paise: int
    currency: str = "INR"
    invoice_id: str | None = None
    raw: dict[str, Any] = field(default_factory=dict)


@dataclass
class ProviderRefund:
    """What a provider tells us about a refund it was asked to make.

    `status` is the provider's own word, mapped by `commercial/refunds.py`:
    anything it does not recognise leaves the refund in `processing` for a
    person to resolve rather than being guessed into success or failure.
    """
    id: str
    status: str
    amount_paise: int
    currency: str = "INR"
    raw: dict[str, Any] = field(default_factory=dict)


class PaymentProvider(Protocol):
    name: str
    mode: str

    def key_id(self) -> str | None:
        """The public key the browser's checkout needs. Never the secret."""

    def create_subscription(self, *, provider_plan_id: str, quantity: int, total_count: int,
                            notes: dict[str, Any]) -> ProviderSubscription:
        ...

    def fetch_subscription(self, provider_subscription_id: str) -> ProviderSubscription:
        ...

    def cancel_subscription(self, provider_subscription_id: str, *, at_period_end: bool) -> ProviderSubscription:
        ...

    def fetch_payment(self, provider_payment_id: str) -> ProviderPayment:
        ...

    def refund_payment(self, provider_payment_id: str, *, amount_paise: int,
                       idempotency_key: str, notes: dict[str, Any]) -> ProviderRefund:
        """Return money for a captured payment.

        The only outward money movement in this system. `idempotency_key` is
        the refund record's own, stamped when it was requested, so a retry of a
        call whose answer was lost asks for the same refund rather than a second
        one.
        """
        ...


def get_provider() -> PaymentProvider:
    """The provider this deployment uses. Called per request, never cached, so
    flipping the setting takes effect without a restart."""
    settings = get_settings()
    if settings.razorpay_enabled:
        from Backend.billing.razorpay_client import RazorpayProvider

        return RazorpayProvider()
    from Backend.billing.fake_provider import FakeProvider

    return FakeProvider()


def mode() -> str:
    """'test' or 'live'. Part of every provider key stored in the database."""
    value = (get_settings().razorpay_mode or "test").strip().lower()
    return "live" if value == "live" else "test"


def enabled() -> bool:
    return bool(get_settings().razorpay_enabled)


def webhook_secret() -> str | None:
    """The webhook signing secret.

    With the real provider this must be configured — an unsigned webhook is
    refused rather than trusted. With the fake provider a fixed development
    secret is used so the full webhook path can be exercised offline; it is
    never used when Razorpay is enabled.
    """
    settings = get_settings()
    if settings.razorpay_enabled:
        return settings.razorpay_webhook_secret
    return settings.razorpay_webhook_secret or FAKE_WEBHOOK_SECRET


#: Development-only webhook secret, used solely by the fake provider.
FAKE_WEBHOOK_SECRET = "madhav-fake-razorpay-webhook-secret"
