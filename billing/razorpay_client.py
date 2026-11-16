"""The real Razorpay, over HTTP.

Credentials come from the environment and never leave the server: the key id
reaches the browser only through `GET /billing/checkout/{uid}`, and the key
secret and webhook secret are never returned by any endpoint and never logged.
Nothing here logs a request or response body — a payment payload carries
customer contact details, and an exception message is not the place for them.

Razorpay's own vocabulary is documented, not inferred, but it is also not
verifiable from inside this repo. So: statuses are mapped through an explicit
table (`service.PROVIDER_STATUS`), an unknown one is recorded and ignored
rather than acted on, and reconciliation re-reads the provider as the source of
truth. Confirm the event list against the live dashboard before switching
`RAZORPAY_ENABLED` on.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any

import httpx

from Backend.billing.provider import (ProviderError, ProviderPayment, ProviderRefund,
                                      ProviderSubscription)
from Backend.config import get_settings

log = logging.getLogger("madhav.billing.razorpay")


def _ts(value: Any) -> datetime | None:
    """Razorpay sends epoch seconds."""
    if value in (None, 0, ""):
        return None
    try:
        return datetime.fromtimestamp(int(value), tz=timezone.utc)
    except (TypeError, ValueError, OSError):
        return None


class RazorpayProvider:
    name = "razorpay"

    def __init__(self) -> None:
        settings = get_settings()
        self.mode = "live" if (settings.razorpay_mode or "test").lower() == "live" else "test"
        self._key_id = settings.razorpay_key_id
        self._key_secret = settings.razorpay_key_secret
        self._base = settings.razorpay_api_base.rstrip("/")
        self._timeout = float(settings.razorpay_timeout_s)
        if not self._key_id or not self._key_secret:
            raise ProviderError("Razorpay is enabled but its API keys are not configured.", retryable=False)

    def key_id(self) -> str | None:
        return self._key_id

    # -- plumbing -----------------------------------------------------------

    def _request(self, method: str, path: str, *, json_body: dict[str, Any] | None = None,
                 headers: dict[str, str] | None = None) -> dict[str, Any]:
        url = f"{self._base}{path}"
        try:
            with httpx.Client(timeout=self._timeout) as client:
                response = client.request(method, url, json=json_body, headers=headers or None,
                                          auth=(self._key_id or "", self._key_secret or ""))
        except httpx.TimeoutException as exc:
            raise ProviderError("The payment provider did not respond in time.", retryable=True) from exc
        except httpx.HTTPError as exc:
            raise ProviderError("The payment provider could not be reached.", retryable=True) from exc
        if response.status_code >= 400:
            # The body may name the customer; the message must not carry it.
            log.warning("Razorpay %s %s -> %s", method, path, response.status_code)
            raise ProviderError(f"The payment provider refused the request ({response.status_code}).",
                                retryable=response.status_code >= 500, status=response.status_code)
        try:
            return response.json()
        except ValueError as exc:
            raise ProviderError("The payment provider returned something unreadable.", retryable=True) from exc

    # -- subscriptions ------------------------------------------------------

    def create_subscription(self, *, provider_plan_id: str, quantity: int, total_count: int,
                            notes: dict[str, Any]) -> ProviderSubscription:
        body = {"plan_id": provider_plan_id, "quantity": int(quantity),
                "total_count": int(total_count), "customer_notify": 1, "notes": notes}
        return self._subscription(self._request("POST", "/subscriptions", json_body=body))

    def fetch_subscription(self, provider_subscription_id: str) -> ProviderSubscription:
        return self._subscription(self._request("GET", f"/subscriptions/{provider_subscription_id}"))

    def cancel_subscription(self, provider_subscription_id: str, *, at_period_end: bool) -> ProviderSubscription:
        body = {"cancel_at_cycle_end": 1 if at_period_end else 0}
        return self._subscription(
            self._request("POST", f"/subscriptions/{provider_subscription_id}/cancel", json_body=body))

    def fetch_payment(self, provider_payment_id: str) -> ProviderPayment:
        row = self._request("GET", f"/payments/{provider_payment_id}")
        return ProviderPayment(str(row.get("id")), str(row.get("status")), int(row.get("amount") or 0),
                               str(row.get("currency") or "INR"), row.get("invoice_id"), row)

    def refund_payment(self, provider_payment_id: str, *, amount_paise: int,
                       idempotency_key: str, notes: dict[str, Any]) -> ProviderRefund:
        """Return money for a captured payment.

        `speed: normal` deliberately, not `optimum`: an instant refund costs
        more and the difference is invisible to the customer, who is told the
        money is on its way either way.

        The idempotency key is sent as a note as well as a header. Razorpay
        honours the header; the note means that if the header is ever dropped by
        something in between, the key is still visible on the refund in their
        dashboard and a duplicate can be recognised by a person.
        """
        body = {"amount": int(amount_paise), "speed": "normal",
                "notes": {**notes, "idempotency_key": idempotency_key}}
        row = self._request("POST", f"/payments/{provider_payment_id}/refund", json_body=body,
                            headers={"X-Payment-Idempotency-Key": idempotency_key})
        return ProviderRefund(str(row.get("id")), str(row.get("status")),
                              int(row.get("amount") or 0), str(row.get("currency") or "INR"), row)

    @staticmethod
    def _subscription(row: dict[str, Any]) -> ProviderSubscription:
        return ProviderSubscription(
            str(row.get("id")), str(row.get("status")), _ts(row.get("current_start")),
            _ts(row.get("current_end")), int(row.get("quantity") or 1), int(row.get("paid_count") or 0),
            row.get("short_url"), row,
        )
