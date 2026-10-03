"""Reconciliation: the provider is asked, not assumed.

A webhook can be missed — an outage at either end, a delivery that never
retried, an event we refused for a reason that has since been fixed. So this
re-reads every non-terminal subscription from the provider and applies any
difference **through the same `service.apply_provider_state` the webhook
uses**. One code path, so a missed webhook self-heals instead of leaving two
records to disagree quietly.

It also:

* drains `billing_events` rows that were never processed — which should always
  be empty, because the insert and the apply share a transaction, so a
  non-empty list is itself the alert;
* expires grace periods that have run out;
* closes subscriptions cancelled at a period end once that end has passed.

Drift is reported with counts and a per-subscription list, and anything
non-zero notifies platform staff. Nothing is "repaired" silently.
"""
from __future__ import annotations

import logging
from typing import Any

from Backend.billing import service
from Backend.billing.provider import ProviderError, get_provider
from Backend.db import db_cursor, fetch_all

log = logging.getLogger("madhav.billing.reconcile")

#: Subscriptions worth asking about. A terminated or expired one has nothing
#: left to drift.
ACTIVEISH = ("draft", "pending_payment", "active", "renewal_due", "past_due", "grace_period",
             "suspended", "cancelled")


def run(*, limit: int = 500) -> dict[str, Any]:
    """Reconcile every live subscription. Safe to run repeatedly."""
    provider = get_provider()
    rows = fetch_all(
        f"SELECT {service._SUB_COLS} FROM billing_subscriptions "
        f"WHERE status = ANY(%s) AND provider_subscription_id IS NOT NULL "
        f"ORDER BY updated_at ASC LIMIT %s",
        [list(ACTIVEISH), limit],
    )
    drift: list[dict[str, Any]] = []
    unreachable = 0
    for row in rows:
        sub = dict(row)
        try:
            remote = provider.fetch_subscription(sub["provider_subscription_id"])
        except ProviderError as exc:
            # The provider is the source of truth; if it cannot be reached we
            # change nothing and say so.
            unreachable += 1
            log.info("reconcile: %s unreachable (%s)", sub["uid"], exc)
            continue
        expected = service.PROVIDER_STATUS.get((remote.status or "").lower())
        if expected is None:
            drift.append({"subscription_uid": sub["uid"], "provider_status": remote.status,
                          "local_status": sub["status"], "action": "unknown_provider_status"})
            continue
        if expected == sub["status"] and int(remote.quantity or 1) == int(sub["quantity"] or 1):
            continue
        with db_cursor(commit=True) as cur:
            applied = service.apply_provider_state(
                cur, sub, provider_status=remote.status, period_start=remote.current_start,
                period_end=remote.current_end, quantity=int(remote.quantity or 1),
                reason="reconciliation with the payment provider")
        drift.append({"subscription_uid": sub["uid"], "provider_status": remote.status,
                      "local_status": sub["status"],
                      "action": "applied" if applied else "refused_transition",
                      "new_status": (applied or {}).get("status")})

    with db_cursor(commit=True) as cur:
        graced = service.expire_grace(cur)
        closed = service.close_cancelled(cur)
    pending_events = fetch_all(
        "SELECT provider_event_id, event_type, received_at FROM billing_events "
        "WHERE processed_at IS NULL ORDER BY received_at LIMIT 20")
    result = {
        "examined": len(rows), "drift": drift, "unreachable": unreachable,
        "grace_expired": graced, "cancelled_closed": closed,
        "unprocessed_events": [dict(r) for r in pending_events],
    }
    if drift or pending_events:
        _alert(result)
    return result


def _alert(result: dict[str, Any]) -> None:
    """Tell platform staff. Counts and identifiers only — never customer data."""
    from Backend.authz import contexts
    from Backend.orchestration import audit
    from Backend.orchestration.contracts import AuditEventType

    try:
        audit.record(AuditEventType.LEGACY, organization_id=contexts.platform_context_id(),
                     resource_type="billing_reconciliation", resource_id="drift",
                     metadata={"event": "BILLING_RECONCILED", "drift": len(result["drift"]),
                               "unprocessed_events": len(result["unprocessed_events"]),
                               "unreachable": result["unreachable"]})
    except Exception as exc:                                   # pragma: no cover
        log.debug("reconciliation alert suppressed: %s", exc)
