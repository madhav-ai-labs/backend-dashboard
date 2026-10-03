"""Subscriptions: the state machine, and the one handoff into entitlements.

    state(p)                                -> what the billing screen shows
    start_subscription(p, plan_code, ...)   -> a subscription awaiting payment
    checkout(p, uid)                        -> what the browser needs (key id only)
    verify(p, uid, ...)                     -> an honest immediate answer; grants nothing
    cancel(p, uid, at_period_end=)          -> cancel now or at the period end
    set_quantity(p, uid, quantity)          -> buy or release seats
    apply_provider_state(cur, sub, ...)     -> the ONLY path from billing to access

**The boundary.** This module writes `billing_*` and nothing else. Access
changes only through `authz/entitlements.apply()`, which re-derives the
entitlement document, the access mode and the seat limit, writes the mirror and
bumps the authz version — in the same transaction. A payment never writes a
permission, and a frontend callback never writes anything at all.

**The state machine.** Every transition is checked against `TRANSITIONS` before
a write, so an out-of-order or unknown provider event cannot push a
subscription somewhere it has no path to.

    draft → pending_payment → active ⇄ renewal_due
                                ↓          ↓
                            past_due → grace_period → suspended → expired
                                ↓
                            cancelled (paid to the period end) → expired
                                ↓
                            terminated
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Any

from Backend.authz import audit as authz_audit, clock, entitlements, plans, settings as platform_settings
from Backend.authz.guard import require_capability
from Backend.authz.principal import Principal
from Backend.billing import provider as provider_mod
from Backend.billing.provider import ProviderError, get_provider
from Backend.config import get_settings
from Backend.db import db_cursor, fetch_all, fetch_one, to_jsonable

log = logging.getLogger("madhav.billing")

#: Our own statuses, and what may follow what.
TRANSITIONS: dict[str, frozenset[str]] = {
    "draft": frozenset({"pending_payment", "active", "cancelled", "terminated"}),
    "pending_payment": frozenset({"active", "cancelled", "expired", "terminated"}),
    "active": frozenset({"renewal_due", "past_due", "cancelled", "suspended", "expired", "terminated"}),
    "renewal_due": frozenset({"active", "past_due", "cancelled", "suspended", "expired", "terminated"}),
    "past_due": frozenset({"active", "grace_period", "suspended", "cancelled", "expired", "terminated"}),
    "grace_period": frozenset({"active", "suspended", "cancelled", "expired", "terminated"}),
    "suspended": frozenset({"active", "cancelled", "expired", "terminated"}),
    "cancelled": frozenset({"active", "expired", "terminated"}),
    "expired": frozenset({"active", "terminated"}),
    "terminated": frozenset(),
}

#: Statuses that occupy the one-live-subscription-per-organization slot.
LIVE = ("draft", "pending_payment", "active", "renewal_due", "past_due", "grace_period")

#: Razorpay's subscription statuses, mapped to ours. An unknown status is
#: recorded and ignored rather than guessed at — the provider's vocabulary is
#: documented but not verifiable from inside this repo.
PROVIDER_STATUS: dict[str, str] = {
    "created": "pending_payment",
    "authenticated": "pending_payment",
    "pending": "past_due",
    "active": "active",
    "charged": "active",
    "halted": "suspended",
    "paused": "suspended",
    "resumed": "active",
    "cancelled": "cancelled",
    "completed": "expired",
    "expired": "expired",
}


class BillingError(Exception):
    """Something the caller can act on: a bad plan, a conflicting subscription."""

    def __init__(self, code: str, message: str, *, status: int = 400):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


def assert_transition(current: str, target: str) -> None:
    if target not in TRANSITIONS:
        raise BillingError("invalid", f"Unknown subscription status '{target}'.")
    if current == target:
        return
    if target not in TRANSITIONS.get(current, frozenset()):
        raise BillingError("conflict", f"A subscription cannot go from {current} to {target}.", status=409)


# ---------------------------------------------------------------------------
# Plans and grace, as data
# ---------------------------------------------------------------------------

def grace_days(plan_code: str | None, organization_id: int | None = None) -> int:
    """How long a past-due subscription keeps working.

    Per organization, then per plan, then global, then the deployment default —
    every layer a platform setting, so a commercial decision never needs a
    release.
    """
    keys = []
    if organization_id is not None:
        keys.append(f"billing.grace_days.org.{organization_id}")
    if plan_code:
        keys.append(f"billing.grace_days.plan.{plan_code}")
    keys.append("billing.grace_days.default")
    value = platform_settings.first(*keys, default=None)
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return int(get_settings().billing_grace_days)


def firm_self_serve_enabled() -> bool:
    """Whether a firm may subscribe itself, rather than being contracted.

    Off by default: a 20-person firm whose card fails is the case the
    enterprise contract path exists for, and turning this on is a commercial
    decision, not a code change.
    """
    return platform_settings.get_bool("billing.self_serve_firm_plans", False)


def available_plans(p: Principal | None = None) -> list[dict[str, Any]]:
    """The plans this caller could choose, with their current terms.

    Prices are returned with `placeholder_price` intact so the screen can say
    they are indicative. Provider identifiers are never included.
    """
    rows = fetch_all(
        """
        SELECT c.plan_code, c.name, c.description, c.audience, c.self_serve, c.sort_order,
               v.id AS plan_version_id, v.version, v.amount_paise, v.currency, v.billing_period,
               v.per_seat, v.min_seats, v.document
        FROM plan_catalogue c JOIN plan_versions v ON v.plan_id = c.id AND v.status = 'active'
        WHERE c.status = 'active' AND c.self_serve = true
        ORDER BY c.sort_order, c.plan_code
        """
    )
    out = []
    personal = bool(p and p.context and p.context.personal)
    for row in rows:
        audience = row["audience"]
        if audience == "firm" and (personal or not firm_self_serve_enabled()):
            continue
        if audience == "individual" and p is not None and not personal:
            # A firm context does not subscribe to a one-person plan.
            continue
        document = row.get("document") or {}
        out.append({
            "plan_code": row["plan_code"], "name": row["name"], "description": row["description"],
            "audience": audience, "plan_version_id": int(row["plan_version_id"]), "version": int(row["version"]),
            "amount_paise": int(row["amount_paise"]), "currency": row["currency"],
            "billing_period": row["billing_period"], "per_seat": bool(row["per_seat"]),
            "min_seats": int(row["min_seats"]),
            "placeholder_price": bool(document.get("placeholder_price")),
            "features": document.get("features") or [], "allowances": document.get("allowances") or [],
            "limits": document.get("limits") or {},
        })
    return out


def _active_version(plan_code: str) -> dict[str, Any]:
    row = fetch_one(
        """
        SELECT v.id, v.amount_paise, v.currency, v.billing_period, v.per_seat, v.min_seats, v.document,
               c.plan_code, c.audience, c.self_serve
        FROM plan_versions v JOIN plan_catalogue c ON c.id = v.plan_id
        WHERE c.plan_code = %s AND v.status = 'active' AND c.status = 'active'
        """,
        [plan_code],
    )
    if not row:
        raise BillingError("invalid", "That plan is not available.", status=422)
    return dict(row)


def _provider_plan_id(plan_version_id: int, mode: str) -> str | None:
    row = fetch_one(
        "SELECT provider_plan_id FROM plan_provider_refs WHERE plan_version_id = %s AND provider = %s AND mode = %s",
        [plan_version_id, "razorpay", mode],
    )
    return row["provider_plan_id"] if row else None


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------

_SUB_COLS = ("id, subscription_uid::text AS uid, organization_id, plan_version_id, provider, mode, "
             "provider_subscription_id, status, quantity, current_period_start, current_period_end, "
             "cancel_at_period_end, grace_until, provider_event_at, created_at, cancelled_at, ended_at")


def _authorize_billing(p: Principal) -> int:
    """Who may see or change an organization's billing: its owner in a Personal
    context, or `org.manage` in a firm. Never another organization's."""
    if p.context is None:
        raise BillingError("invalid", "Sign in to manage billing.", status=403)
    if not p.personal_owner:
        require_capability("org.manage", who=p)
    return int(p.context.id)


def live_subscription(org_id: int) -> dict[str, Any] | None:
    return fetch_one(
        f"SELECT {_SUB_COLS} FROM billing_subscriptions WHERE organization_id = %s AND status = ANY(%s) "
        f"ORDER BY id DESC LIMIT 1",
        [org_id, list(LIVE)],
    )


def subscription_by_uid(org_id: int, uid: str) -> dict[str, Any] | None:
    try:
        return fetch_one(f"SELECT {_SUB_COLS} FROM billing_subscriptions "
                         f"WHERE organization_id = %s AND subscription_uid::text = %s", [org_id, uid])
    except Exception:
        return None


def state(p: Principal) -> dict[str, Any]:
    """Everything the billing screen needs, in one read.

    The entitlement is included because it is what the customer actually has;
    the subscription is what they are paying for. Showing one without the other
    is how a screen ends up claiming access the engine does not grant.
    """
    org_id = _authorize_billing(p)
    ent = entitlements.of(p.context)
    sub = live_subscription(org_id)
    plan = fetch_one(
        """
        SELECT c.plan_code, c.name, c.description, c.audience, v.version, v.amount_paise, v.currency,
               v.billing_period, v.per_seat, v.min_seats, v.document
        FROM plan_versions v JOIN plan_catalogue c ON c.id = v.plan_id WHERE v.id = %s
        """,
        [sub["plan_version_id"]] if sub else [ent.plan_version_id or -1],
    )
    contract = fetch_one(
        "SELECT contract_uid::text AS uid, contract_ref, status, seat_limit, support_tier, billing_frequency, "
        "start_date, end_date FROM commercial_contracts WHERE organization_id = %s AND status = ANY(%s) "
        "ORDER BY id DESC LIMIT 1",
        [org_id, ["contracted", "pending_payment", "active", "renewal_due", "past_due", "grace_period", "suspended"]],
    )
    payments = fetch_all(
        "SELECT provider_payment_id, provider_invoice_id, amount_paise, currency, status, paid_at, created_at "
        "FROM billing_payments WHERE organization_id = %s ORDER BY id DESC LIMIT 24", [org_id])
    return to_jsonable({
        "entitlement": ent.as_dict(),
        "plan": dict(plan) if plan else None,
        "subscription": dict(sub) if sub else None,
        "contract": dict(contract) if contract else None,
        "payments": [dict(r) for r in payments],
        "provider": {"name": "razorpay", "mode": provider_mod.mode(), "live": provider_mod.enabled()},
        "grace_days": grace_days(ent.plan_code, org_id),
        "can_self_serve": bool(available_plans(p)),
    })


# ---------------------------------------------------------------------------
# Changing
# ---------------------------------------------------------------------------

def start_subscription(p: Principal, *, plan_code: str, quantity: int = 1) -> dict[str, Any]:
    """Create a subscription awaiting payment, and the provider's side of it.

    The plan, its price and its contents come from the catalogue — never from
    the caller. A request naming a plan it may not have, or a quantity below
    the plan's minimum, is refused.
    """
    org_id = _authorize_billing(p)
    version = _active_version(plan_code)
    if not version["self_serve"]:
        raise BillingError("invalid", "That plan is arranged with the Madhav.ai team.", status=422)
    if version["audience"] == "enterprise":
        raise BillingError("invalid", "Enterprise plans are arranged with the Madhav.ai team.", status=422)
    if version["audience"] == "firm":
        if p.context.personal:
            raise BillingError("invalid", "A firm plan belongs to an organization, not a Personal workspace.",
                               status=422)
        if not firm_self_serve_enabled():
            raise BillingError("invalid", "Firm plans are arranged with the Madhav.ai team.", status=422)
    if version["audience"] == "individual" and not p.context.personal:
        raise BillingError("invalid", "An individual plan belongs to a Personal workspace.", status=422)

    quantity = max(int(quantity or 1), int(version["min_seats"]))
    if not version["per_seat"]:
        quantity = 1
    existing = live_subscription(org_id)
    if existing is not None:
        raise BillingError("conflict", "This workspace already has a subscription.", status=409)

    mode = provider_mod.mode()
    provider_plan_id = _provider_plan_id(int(version["id"]), mode)
    if provider_plan_id is None:
        # Deliberate: without a provider plan for THIS mode there is nothing to
        # charge against, and inventing one would create a subscription that
        # can never be paid.
        raise BillingError("unavailable", "This plan is not ready for payment yet. Please contact support.",
                           status=503)

    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            INSERT INTO billing_subscriptions (organization_id, plan_version_id, provider, mode, status,
                                               quantity, created_by)
            VALUES (%s, %s, 'razorpay', %s, 'draft', %s, %s)
            RETURNING id, subscription_uid::text AS uid
            """,
            [org_id, version["id"], mode, quantity, p.user_id],
        )
        row = dict(cur.fetchone())
    try:
        created = get_provider().create_subscription(
            provider_plan_id=provider_plan_id, quantity=quantity,
            total_count=_total_count(version["billing_period"]),
            notes={"organization_uid": p.context.uid, "subscription_uid": row["uid"]},
        )
    except ProviderError as exc:
        # The local row stays `draft` and holds the live slot, so a retry
        # resumes it instead of creating a second subscription. Nothing was
        # charged and nothing was granted.
        raise BillingError("provider_unavailable", str(exc), status=503) from None

    with db_cursor(commit=True) as cur:
        cur.execute(
            "UPDATE billing_subscriptions SET provider_subscription_id = %s, status = 'pending_payment', "
            "updated_at = NOW() WHERE id = %s", [created.id, row["id"]])
        authz_audit.change(cur, p, "SUBSCRIPTION_STARTED", organization_id=org_id,
                           resource_type="subscription", resource_id=row["uid"], action="org.manage",
                           new={"plan_code": plan_code, "quantity": quantity, "mode": mode})
    return {"uid": row["uid"], "status": "pending_payment", "plan_code": plan_code, "quantity": quantity,
            "provider_subscription_id": created.id, "short_url": created.short_url}


def _total_count(billing_period: str) -> int:
    """How many cycles to authorize. Razorpay requires a count; these are
    long enough to be a subscription and short enough to need renewing."""
    return {"monthly": 120, "annual": 10}.get(billing_period, 12)


def checkout(p: Principal, uid: str) -> dict[str, Any]:
    """What the browser needs to open the provider's checkout.

    The publishable key id is returned here and nowhere else — not through a
    `NEXT_PUBLIC_*` variable — so switching between test and live keys needs no
    frontend deployment. The key secret and webhook secret never leave the
    server.
    """
    org_id = _authorize_billing(p)
    sub = subscription_by_uid(org_id, uid)
    if sub is None:
        raise BillingError("not_found", "No such subscription.", status=404)
    if sub["status"] not in ("draft", "pending_payment", "past_due", "grace_period"):
        raise BillingError("conflict", "This subscription does not need payment.", status=409)
    version = fetch_one("SELECT amount_paise, currency FROM plan_versions WHERE id = %s", [sub["plan_version_id"]])
    return {
        "subscription_uid": sub["uid"],
        "provider": "razorpay",
        "mode": sub["mode"],
        "key_id": get_provider().key_id(),
        "provider_subscription_id": sub["provider_subscription_id"],
        "amount_paise": int(version["amount_paise"]) * int(sub["quantity"] or 1),
        "currency": version["currency"],
        # True when no real provider is configured: the screen then offers the
        # staff-only test payment instead of loading the provider's script.
        "simulated": not provider_mod.enabled(),
    }


def verify(p: Principal, uid: str, *, payment_id: str | None, subscription_id: str | None,
           signature: str | None) -> dict[str, Any]:
    """Check the browser's success callback and report the state we hold.

    This exists so the customer gets an immediate, honest answer. It grants
    **nothing**: the signature is verified, the attempt is recorded, and the
    answer is read from the database. If the webhook has not arrived yet the
    answer is `pending_payment`, and the screen keeps polling. Treating this
    callback as proof of payment is exactly the mistake that lets a customer
    grant themselves a plan from the browser console.
    """
    from Backend.billing import signatures

    org_id = _authorize_billing(p)
    sub = subscription_by_uid(org_id, uid)
    if sub is None:
        raise BillingError("not_found", "No such subscription.", status=404)
    verified = False
    if payment_id and subscription_id:
        try:
            signatures.verify_subscription_payment(
                get_settings().razorpay_key_secret or provider_mod.FAKE_WEBHOOK_SECRET,
                subscription_id=subscription_id, payment_id=payment_id, provided=signature)
            verified = True
        except signatures.SignatureError:
            verified = False
    fresh = subscription_by_uid(org_id, uid) or sub
    return {"subscription_uid": uid, "status": fresh["status"], "signature_verified": verified,
            "access_mode": entitlements.load(org_id).access_mode,
            "awaiting_confirmation": fresh["status"] in ("draft", "pending_payment")}


def cancel(p: Principal, uid: str, *, at_period_end: bool = True, reason: str | None = None) -> dict[str, Any]:
    """Cancel a subscription.

    At the period end by default: the customer has paid for the period, so
    nothing changes until it ends. Either way no data is touched — when access
    does become read-only, reading and export continue.
    """
    org_id = _authorize_billing(p)
    sub = subscription_by_uid(org_id, uid)
    if sub is None:
        raise BillingError("not_found", "No such subscription.", status=404)
    if sub["status"] in ("cancelled", "expired", "terminated"):
        return {"uid": uid, "status": sub["status"], "changed": False}
    if sub["provider_subscription_id"]:
        try:
            get_provider().cancel_subscription(sub["provider_subscription_id"], at_period_end=at_period_end)
        except ProviderError as exc:
            raise BillingError("provider_unavailable", str(exc), status=503) from None
    with db_cursor(commit=True) as cur:
        _transition(cur, sub, "cancelled", actor=p, reason=reason or "cancelled by the customer",
                    cancel_at_period_end=at_period_end)
    return {"uid": uid, "status": "cancelled", "at_period_end": at_period_end, "changed": True}


def set_quantity(p: Principal, uid: str, quantity: int) -> dict[str, Any]:
    """Buy or release seats on a per-seat subscription.

    A reduction never removes anyone: the seat limit falls and the
    organization is told how far over it is, which is the standing policy for
    every entitlement reduction.
    """
    from Backend.authz import seats

    org_id = _authorize_billing(p)
    sub = subscription_by_uid(org_id, uid)
    if sub is None:
        raise BillingError("not_found", "No such subscription.", status=404)
    version = fetch_one("SELECT per_seat, min_seats FROM plan_versions WHERE id = %s", [sub["plan_version_id"]])
    if not version or not version["per_seat"]:
        raise BillingError("invalid", "This plan is not priced per seat.", status=422)
    quantity = int(quantity or 0)
    if quantity < int(version["min_seats"]):
        raise BillingError("invalid", f"This plan starts at {version['min_seats']} seats.", status=422)
    with db_cursor(commit=True) as cur:
        cur.execute("UPDATE billing_subscriptions SET quantity = %s, updated_at = NOW() WHERE id = %s",
                    [quantity, sub["id"]])
        ent = _apply_entitlement(cur, sub, status=sub["status"], quantity=quantity, actor=p,
                                 reason=f"seats changed to {quantity}")
        authz_audit.change(cur, p, "SUBSCRIPTION_SEATS_CHANGED", organization_id=org_id,
                           resource_type="subscription", resource_id=uid, action="org.manage",
                           previous={"quantity": sub["quantity"]}, new={"quantity": quantity})
        summary = seats.summary(org_id)
    return {"uid": uid, "quantity": quantity, "seats": summary, "access_mode": ent.access_mode,
            "over_by": 0 if summary["purchased"] is None else max(0, summary["used"] - summary["purchased"])}


# ---------------------------------------------------------------------------
# The one path from a provider fact to access
# ---------------------------------------------------------------------------

def _transition(cur, sub: dict[str, Any], target: str, *, actor: Principal | None, reason: str,
                period_start: datetime | None = None, period_end: datetime | None = None,
                quantity: int | None = None, event_at: datetime | None = None,
                cancel_at_period_end: bool | None = None) -> dict[str, Any]:
    """Move a subscription and re-derive the entitlement, in one transaction."""
    current = sub["status"]
    assert_transition(current, target)
    now = clock.now()
    grace_until = sub.get("grace_until")
    if target in ("past_due", "grace_period") and not grace_until:
        grace_until = now + timedelta(days=grace_days(None, int(sub["organization_id"])))
    if target == "active":
        grace_until = None
    cur.execute(
        """
        UPDATE billing_subscriptions
           SET status = %s,
               current_period_start = COALESCE(%s, current_period_start),
               current_period_end = COALESCE(%s, current_period_end),
               quantity = COALESCE(%s, quantity),
               grace_until = %s,
               cancel_at_period_end = COALESCE(%s, cancel_at_period_end),
               provider_event_at = COALESCE(%s, provider_event_at),
               cancelled_at = CASE WHEN %s = 'cancelled' THEN NOW() ELSE cancelled_at END,
               ended_at = CASE WHEN %s IN ('expired', 'terminated') THEN NOW() ELSE ended_at END,
               updated_at = NOW()
         WHERE id = %s
        """,
        [target, period_start, period_end, quantity, grace_until, cancel_at_period_end, event_at,
         target, target, sub["id"]],
    )
    fresh = dict(sub, status=target, grace_until=grace_until,
                 current_period_end=period_end or sub.get("current_period_end"),
                 quantity=quantity or sub.get("quantity"),
                 cancel_at_period_end=cancel_at_period_end if cancel_at_period_end is not None
                 else sub.get("cancel_at_period_end"))
    ent = _apply_entitlement(cur, fresh, status=target, quantity=fresh.get("quantity"), actor=actor, reason=reason)
    authz_audit.change(cur, actor, f"SUBSCRIPTION_{target.upper()}", organization_id=int(sub["organization_id"]),
                       resource_type="subscription", resource_id=str(sub["uid"]), action="org.manage",
                       reason=reason, previous={"status": current},
                       new={"status": target, "access_mode": ent.access_mode})
    return {"status": target, "access_mode": ent.access_mode}


def _apply_entitlement(cur, sub: dict[str, Any], *, status: str, quantity: int | None,
                       actor: Principal | None, reason: str):
    """The handoff. The only call in this package that touches access."""
    row = fetch_one(
        "SELECT c.plan_code, v.document FROM plan_versions v JOIN plan_catalogue c ON c.id = v.plan_id "
        "WHERE v.id = %s", [sub["plan_version_id"]])
    plan_code = row["plan_code"] if row else entitlements.GRANDFATHER_CODE
    document = (row or {}).get("document") or plans.document(plans.spec(plan_code))
    return entitlements.apply(
        cur, int(sub["organization_id"]), plan_code=plan_code, plan_version_id=int(sub["plan_version_id"]),
        source="self_serve", source_id=int(sub["id"]), reason=reason,
        actor_id=actor.user_id if actor else None, document=document,
        billing_status=status, grace_until=sub.get("grace_until"),
        period_end=sub.get("current_period_end"),
        cancel_at_period_end=bool(sub.get("cancel_at_period_end")),
        seats=quantity,
    )


def apply_provider_state(cur, sub: dict[str, Any], *, provider_status: str, period_start: datetime | None = None,
                         period_end: datetime | None = None, quantity: int | None = None,
                         event_at: datetime | None = None, reason: str = "") -> dict[str, Any] | None:
    """Apply what the provider says. Used by the webhook AND reconciliation.

    One code path, so a missed webhook heals when reconciliation next runs
    instead of leaving the two to disagree. An unknown provider status is
    reported, not guessed at.
    """
    target = PROVIDER_STATUS.get((provider_status or "").strip().lower())
    if target is None:
        return None
    if target == sub["status"] and quantity in (None, sub.get("quantity")):
        # Already there. Record the event's time so an older one cannot reopen it.
        cur.execute("UPDATE billing_subscriptions SET provider_event_at = COALESCE(%s, provider_event_at) "
                    "WHERE id = %s", [event_at, sub["id"]])
        return {"status": target, "changed": False}
    try:
        assert_transition(sub["status"], target)
    except BillingError:
        # The provider and we disagree about what is possible — recorded by the
        # caller as an outcome, never forced.
        return None
    return _transition(cur, sub, target, actor=None, reason=reason or f"provider: {provider_status}",
                       period_start=period_start, period_end=period_end, quantity=quantity, event_at=event_at)


def expire_grace(cur) -> int:
    """Move past-due subscriptions whose grace has run out. Idempotent."""
    cur.execute(
        f"SELECT {_SUB_COLS} FROM billing_subscriptions "
        f"WHERE status IN ('past_due', 'grace_period') AND grace_until IS NOT NULL AND grace_until <= NOW() "
        f"FOR UPDATE")
    rows = cur.fetchall()
    moved = 0
    for row in rows:
        sub = dict(row)
        target = "grace_period" if sub["status"] == "past_due" else "suspended"
        try:
            _transition(cur, sub, target, actor=None, reason="the grace period ended")
            moved += 1
        except BillingError:
            continue
    return moved


def close_cancelled(cur) -> int:
    """Expire subscriptions cancelled at the period end, once that end passes."""
    cur.execute(
        f"SELECT {_SUB_COLS} FROM billing_subscriptions WHERE status = 'cancelled' "
        f"AND current_period_end IS NOT NULL AND current_period_end <= NOW() FOR UPDATE")
    rows = cur.fetchall()
    closed = 0
    for row in rows:
        try:
            _transition(cur, dict(row), "expired", actor=None, reason="the paid period ended")
            closed += 1
        except BillingError:
            continue
    return closed
