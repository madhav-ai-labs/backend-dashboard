"""The commercial record, across every tenant.

    reads.overview()                 what is on what, and what needs attention
    reads.subscriptions(status=…)    one row per subscription
    reads.organization(org_uid)      one workspace's whole commercial record

Reading only. Every figure is counted from the tables the commercial layer
already maintains; nothing here derives a number that could disagree with them.

## Money is counted in paise, and said in paise

No currency formatting, no division by a hundred, no floats. `amount_paise` is
what the provider works in and what `billing_payments` stores, and every total
here is an integer sum of those. A screen formats; a service that formats has
already lost a rupee somewhere.

## What is deliberately absent

Not one matter, document, draft or client name. A commercial record is the
plan, the subscription, the payments and the seats — which is everything needed
to answer a billing question and nothing that answers a legal one.
"""
from __future__ import annotations

from typing import Any

from Backend.authz import entitlements, seats
from Backend.commercial import grants, refunds
from Backend.db import fetch_all, fetch_one, table_exists


def overview() -> dict[str, Any]:
    """What the commercial landing needs in one call."""
    subs = fetch_all(
        "SELECT status, count(*) AS n FROM billing_subscriptions GROUP BY status ORDER BY status")
    plans_in_use = fetch_all(
        "SELECT plan_code, count(*) AS n FROM org_entitlements GROUP BY plan_code "
        "ORDER BY n DESC, plan_code")
    money = fetch_one(
        """
        SELECT COALESCE(sum(amount_paise) FILTER (WHERE status = 'captured'), 0) AS captured_paise,
               COALESCE(sum(amount_paise) FILTER (WHERE status = 'refunded'), 0) AS refunded_paise,
               count(*) FILTER (WHERE status = 'failed') AS failed_payments,
               count(*) FILTER (WHERE status = 'disputed') AS disputed_payments,
               count(*) FILTER (WHERE mode = 'live') AS live_mode_payments,
               count(*) AS payments
          FROM billing_payments
        """)
    unprocessed = fetch_one(
        "SELECT count(*) AS n FROM billing_events WHERE processed_at IS NULL")
    return {
        "subscriptions": {row["status"]: int(row["n"]) for row in subs},
        "plans_in_use": [{"plan_code": row["plan_code"], "organizations": int(row["n"])}
                         for row in plans_in_use],
        "payments": {k: int(v) for k, v in (money or {}).items()},
        # Should always be zero: the insert and the apply share a transaction,
        # so a non-empty queue is itself the alert.
        "unprocessed_provider_events": int((unprocessed or {}).get("n") or 0),
        "refunds": {
            "configured": refunds.available(),
            "awaiting_decision": _count("billing_refunds", "status = 'requested'"),
            "unresolved": _count("billing_refunds", "status = 'processing'"),
            "returned_paise": _sum("billing_refunds", "amount_paise", "status = 'refunded'"),
        },
        "complimentary": {
            "configured": grants.available(),
            "in_force": _count("complimentary_grants",
                               "lapsed_at IS NULL AND revoked_at IS NULL AND expires_at > NOW()"),
            # The measure of whether the maintenance pass is running, and the
            # only state in which somebody has access they are not entitled to.
            "overdue": len(grants.overdue()),
        },
        "provider": _provider_state(),
    }


def _provider_state() -> dict[str, Any]:
    """Which provider is live, said plainly.

    A deployment running the development provider must never look like one
    taking real money. `mode` is on every payment and every refund row for the
    same reason.
    """
    from Backend.billing import provider as provider_mod

    return {"name": provider_mod.get_provider().name,
            "mode": provider_mod.mode(),
            "real_provider_enabled": provider_mod.enabled()}


def _count(table: str, where: str) -> int | None:
    if not table_exists(table):
        return None
    row = fetch_one(f"SELECT count(*) AS n FROM {table} WHERE {where}")
    return int((row or {}).get("n") or 0)


def _sum(table: str, column: str, where: str) -> int | None:
    if not table_exists(table):
        return None
    row = fetch_one(f"SELECT COALESCE(sum({column}), 0) AS total FROM {table} WHERE {where}")
    return int((row or {}).get("total") or 0)


def subscriptions(*, status: str | None = None, plan_code: str | None = None,
                  limit: int = 50, after_id: int | None = None) -> dict[str, Any]:
    limit = max(1, min(int(limit), 200))
    rows = fetch_all(
        """
        SELECT s.id, s.subscription_uid::text AS uid, s.status, c.plan_code, s.quantity,
               pv.amount_paise, pv.billing_period, pv.per_seat,
               s.current_period_end, s.cancel_at_period_end, s.grace_until, s.mode,
               s.created_at, s.updated_at,
               o.name AS organization, o.org_uid::text AS organization_uid,
               o.access_mode, o.lifecycle_state
          FROM billing_subscriptions s
          JOIN organizations o ON o.id = s.organization_id
          -- A subscription names a plan *version*, never a plan code: the price
          -- somebody agreed to is the version, and the code is its label.
          LEFT JOIN plan_versions pv ON pv.id = s.plan_version_id
          LEFT JOIN plan_catalogue c ON c.id = pv.plan_id
         WHERE (%s::text IS NULL OR s.status = %s)
           AND (%s::text IS NULL OR c.plan_code = %s)
           AND (%s::bigint IS NULL OR s.id > %s)
         ORDER BY s.id
         LIMIT %s
        """,
        [status, status, plan_code, plan_code, after_id, after_id, limit + 1])
    more = len(rows) > limit
    rows = rows[:limit]
    return {"results": [{k: v for k, v in row.items() if k != "id"} for row in rows],
            "has_more": more,
            "next_after_id": int(rows[-1]["id"]) if rows and more else None}


def organization(org_uid: str) -> dict[str, Any] | None:
    """One workspace's commercial record, end to end."""
    org = fetch_one(
        "SELECT id, org_uid::text AS uid, name, org_type, plan_code, access_mode, "
        "lifecycle_state, seat_limit, entitlement_version FROM organizations "
        "WHERE org_uid::text = %s", [org_uid])
    if org is None:
        return None
    org_id = int(org["id"])
    subscription = fetch_all(
        """
        SELECT s.subscription_uid::text AS uid, s.status, c.plan_code, s.quantity, s.mode,
               pv.amount_paise, pv.billing_period, pv.per_seat, pv.version AS plan_version,
               s.current_period_start, s.current_period_end, s.cancel_at_period_end, s.grace_until,
               s.provider_subscription_id, s.created_at, s.updated_at
          FROM billing_subscriptions s
          LEFT JOIN plan_versions pv ON pv.id = s.plan_version_id
          LEFT JOIN plan_catalogue c ON c.id = pv.plan_id
         WHERE s.organization_id = %s ORDER BY s.id DESC
        """,
        [org_id])
    payments = fetch_all(
        """
        SELECT provider_payment_id, amount_paise, currency, status, mode, paid_at, created_at,
               (SELECT COALESCE(sum(r.amount_paise), 0) FROM billing_refunds r
                 WHERE r.payment_id = billing_payments.id AND r.status = 'refunded')
                 AS refunded_paise
          FROM billing_payments WHERE organization_id = %s ORDER BY created_at DESC LIMIT 100
        """,
        [org_id]) if table_exists("billing_refunds") else fetch_all(
        "SELECT provider_payment_id, amount_paise, currency, status, mode, paid_at, created_at, "
        "0 AS refunded_paise FROM billing_payments WHERE organization_id = %s "
        "ORDER BY created_at DESC LIMIT 100", [org_id])
    history = fetch_all(
        """
        SELECT v.version, v.plan_code, v.access_mode, v.source, v.reason, v.created_at,
               u.email AS actor
          FROM org_entitlement_versions v LEFT JOIN app_users u ON u.id = v.actor_id
         WHERE v.organization_id = %s ORDER BY v.version DESC LIMIT 50
        """,
        [org_id])
    try:
        entitlement = entitlements.load(org_id).as_dict()
    except Exception:  # noqa: BLE001 - a commercial record must not fail on a missing plan row
        entitlement = None
    return {
        "organization_uid": org["uid"],
        "organization": org["name"],
        "org_type": org["org_type"],
        "lifecycle_state": org["lifecycle_state"],
        "access_mode": org["access_mode"],
        "entitlement": entitlement,
        "entitlement_history": history,
        "seats": seats.summary(org_id),
        "subscriptions": subscription,
        "payments": payments,
        "refunds": refunds.listing(organization_uid=org["uid"], limit=50),
        "complimentary_grants": grants.listing(organization_uid=org["uid"], limit=20),
        "complimentary_in_force": grants.live_for(org_id),
    }
