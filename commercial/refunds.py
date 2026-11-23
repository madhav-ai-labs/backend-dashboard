"""Money out: one person asks, a different person agrees, the provider is told.

    refunds.request(actor, provider_payment_id=…, amount_paise=…, reason=…)
    refunds.decide(actor, uid, approve=True, reason=…, password=…)
    refunds.listing(status="requested")

## The pair, and why it is not the generic approval engine

`governance/approvals.py` is the right tool for an action whose payload is a
handful of decided facts. A refund is not that: it needs to know which payment,
how much of it is left, what the provider said and what it called the refund —
and it needs those facts bound to the row, not hashed into an opaque payload.

So a refund is its own pair, exactly as support access is (`support_grants`).
The no-self-decision rule is enforced three ways, which is the pattern this
repository already proved:

1. in Python, before anything is written;
2. in the UPDATE's own `WHERE requested_by <> %s`, so two people racing cannot
   both be the approver;
3. by `CONSTRAINT refund_no_self_decision`, which is the floor under both and
   holds for a hand-written UPDATE in psql.

`platform.refund.request` is therefore **not** in `PLATFORM_NEEDS_APPROVAL` —
see the note there. Requiring a generic approval to raise a refund request
would be an approval request to create an approval request.

## What cannot be refunded

* A payment with no provider id. There is nothing to call, and recording a
  refund nobody can send would be a lie in a ledger.
* A payment that is not `captured`. A failed payment took no money.
* More than is left on it. The remaining amount is counted under
  `pg_advisory_xact_lock` in the same transaction as the insert, the discipline
  `authz/seats.py` uses — so two concurrent requests for the full amount cannot
  both be accepted.

## `processing` is a real state

When the provider has been called and the answer is not known — a timeout, a
dropped connection — the refund sits in `processing` and a person has to find
out what happened. It is not retried automatically and not marked failed,
because the money may well have moved, and the one thing worse than an
unresolved refund is two.
"""
from __future__ import annotations

import logging
import secrets
from typing import Any

from Backend.authz import audit as authz_audit
from Backend.authz.principal import Principal
from Backend.billing.provider import ProviderError, get_provider
from Backend.billing.provider import mode as provider_mode
from Backend.db import db_cursor, fetch_all, fetch_one, table_exists
from Backend.governance import sensitive
from Backend.notifications.security import notify_security

log = logging.getLogger(__name__)

#: What the provider's own word for a refund means here. Anything else leaves
#: the refund in `processing` for a person to resolve, rather than being guessed
#: into success or failure.
PROVIDER_STATUS: dict[str, str] = {
    "processed": "refunded",
    "refunded": "refunded",
    "succeeded": "refunded",
    "failed": "failed",
    "pending": "processing",
    "created": "processing",
}

#: Statuses that hold money against a payment. A rejected, cancelled or failed
#: refund releases it; everything else reserves it, including one that is only
#: requested — two people cannot each be approved for the whole payment.
RESERVING = ("requested", "approved", "processing", "refunded")


class RefundError(Exception):
    def __init__(self, code: str, message: str, *, status: int = 422):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


def available() -> bool:
    """Whether this deployment can record a refund at all.

    Without `schema/platform_commercial.sql` there is nowhere to record one, and
    a refund that is sent to a provider without a local record is the worst
    possible outcome — money gone and nothing saying why. So the action is
    refused rather than attempted.
    """
    return table_exists("billing_refunds")


def _payment(provider_payment_id: str) -> dict[str, Any]:
    row = fetch_one(
        """
        SELECT p.id, p.organization_id, p.provider, p.mode, p.provider_payment_id, p.amount_paise,
               p.currency, p.status, p.paid_at, o.name AS organization, o.org_uid::text AS organization_uid
          FROM billing_payments p JOIN organizations o ON o.id = p.organization_id
         WHERE p.provider_payment_id = %s
        """,
        [provider_payment_id])
    if row is None:
        raise RefundError("not_found", "No such payment.", status=404)
    return row


def _lock(cur, payment_id: int) -> None:
    """Serialise everything that reserves money against one payment, in the
    caller's transaction. Released when it ends, however it ends."""
    cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", [f"refund:payment:{payment_id}"])


def _reserved(cur, payment_id: int) -> int:
    cur.execute(
        "SELECT COALESCE(sum(amount_paise), 0) AS held FROM billing_refunds "
        "WHERE payment_id = %s AND status = ANY(%s)", [payment_id, list(RESERVING)])
    return int(cur.fetchone()["held"])


def remaining(provider_payment_id: str) -> dict[str, Any]:
    """How much of a payment could still be returned. Read-only, so no lock —
    it is a figure to show somebody, and the figure that *decides* is counted
    again under the lock when a refund is actually requested."""
    payment = _payment(provider_payment_id)
    held = 0
    if available():
        row = fetch_one("SELECT COALESCE(sum(amount_paise), 0) AS held FROM billing_refunds "
                        "WHERE payment_id = %s AND status = ANY(%s)",
                        [payment["id"], list(RESERVING)])
        held = int((row or {}).get("held") or 0)
    return {
        "provider_payment_id": payment["provider_payment_id"],
        "organization": payment["organization"],
        "organization_uid": payment["organization_uid"],
        "mode": payment["mode"],
        "status": payment["status"],
        "captured_paise": int(payment["amount_paise"]),
        "already_held_paise": held,
        "remaining_paise": max(0, int(payment["amount_paise"]) - held),
        "currency": payment["currency"],
        "refundable": payment["status"] == "captured" and bool(payment["provider_payment_id"]),
    }


# ---------------------------------------------------------------------------
# Asking
# ---------------------------------------------------------------------------

def request(actor: Principal, *, provider_payment_id: str, amount_paise: int,
            reason: str) -> dict[str, Any]:
    """Ask for money to be returned. Nothing moves until somebody else agrees."""
    # Permission first, then the deployment: a 501 naming an unapplied schema
    # file is information about this deployment, and somebody with no permission
    # to act should not be told it.
    sensitive.gate(actor, "platform.refund.request")
    if not available():
        raise RefundError(
            "not_configured",
            "Refunds need schema/platform_commercial.sql, which is not applied on this "
            "deployment. A refund sent with nowhere to record it is money gone with nothing "
            "saying why.", status=501)
    payment = _payment(provider_payment_id)
    if not payment["provider_payment_id"]:
        raise RefundError("ineligible", "That payment has no provider reference, so there is "
                                        "nothing to ask the provider to return.", status=409)
    if payment["status"] != "captured":
        raise RefundError("ineligible", f"That payment is {payment['status']}, not captured.",
                          status=409)
    amount = int(amount_paise)
    if amount <= 0:
        raise RefundError("invalid", "A refund is for a positive amount, in paise.")

    payload = {"provider_payment_id": payment["provider_payment_id"], "amount_paise": str(amount)}
    key = secrets.token_hex(16)
    with sensitive.perform(actor, "platform.refund.request", action="billing.refund_request",
                           payload=payload, reason=reason,
                           impact=f"Asks a second person to approve returning {amount} paise to "
                                  f"{payment['organization']}.",
                           organization_id=int(payment["organization_id"]),
                           target_type="payment", target_id=payment["provider_payment_id"],
                           risk="high") as cur:
        _lock(cur, int(payment["id"]))
        left = int(payment["amount_paise"]) - _reserved(cur, int(payment["id"]))
        if amount > left:
            raise RefundError(
                "too_large",
                f"That payment has {left} paise left to return, out of {payment['amount_paise']}.",
                status=409)
        cur.execute(
            """
            INSERT INTO billing_refunds
                (payment_id, organization_id, amount_paise, currency, provider, mode, reason,
                 requested_by, idempotency_key)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
            RETURNING id, refund_uid::text AS uid, status, requested_at
            """,
            [payment["id"], payment["organization_id"], amount, payment["currency"],
             payment["provider"], payment["mode"], reason.strip(), actor.user_id, key])
        row = cur.fetchone()
        _event(cur, int(row["id"]), "requested", actor.user_id, reason.strip()[:500])
        authz_audit.change(cur, actor, "PLATFORM_REFUND_REQUESTED",
                           organization_id=int(payment["organization_id"]),
                           resource_type="refund", resource_id=row["uid"],
                           action="platform.refund.request", reason=reason,
                           new={"amount_paise": amount, "payment": payment["provider_payment_id"],
                                "mode": payment["mode"]})
        _tell_operators(cur, row["uid"], payment, amount)
    return {"uid": row["uid"], "status": row["status"], "amount_paise": amount,
            "currency": payment["currency"], "mode": payment["mode"],
            "organization": payment["organization"],
            "awaiting": "a second person's approval"}


def cancel(actor: Principal, uid: str, *, reason: str) -> dict[str, Any]:
    """Withdraw a request that has not been decided.

    Only by whoever asked, and only while it is still `requested`. Somebody
    else withdrawing it would be a decision, and a decision is the other
    capability.
    """
    sensitive.gate(actor, "platform.refund.request")
    if not available():
        raise RefundError("not_configured", "Refunds are not set up on this deployment.",
                          status=501)
    with db_cursor(commit=True) as cur:
        cur.execute(
            "UPDATE billing_refunds SET status = 'cancelled' "
            "WHERE refund_uid::text = %s AND status = 'requested' AND requested_by = %s "
            "RETURNING id, organization_id", [uid, actor.user_id])
        row = cur.fetchone()
        if row is None:
            raise RefundError(
                "conflict",
                "That refund is not yours to withdraw, or it has already been decided.",
                status=409)
        _event(cur, int(row["id"]), "cancelled", actor.user_id, (reason or "").strip()[:500])
        authz_audit.change(cur, actor, "PLATFORM_REFUND_CANCELLED",
                           organization_id=int(row["organization_id"]), resource_type="refund",
                           resource_id=uid, action="platform.refund.request", reason=reason)
    return {"uid": uid, "status": "cancelled"}


# ---------------------------------------------------------------------------
# Deciding
# ---------------------------------------------------------------------------

def decide(actor: Principal, uid: str, *, approve: bool, reason: str,
           password: str | None = None, totp: str | None = None) -> dict[str, Any]:
    """Agree to a refund, or refuse it. Never your own.

    An approval is followed immediately by the provider call, outside the
    transaction — holding a database transaction open across a network call to a
    payment provider would hold locks for as long as their worst response time.
    """
    # The capability first, before any lookup or any word about this
    # deployment. `perform` below checks it again, which is a dictionary
    # lookup against a cached grant set; without this line a caller with no
    # permission learned whether a uid existed, what an account's status
    # was, or which schema file is unapplied.
    sensitive.gate(actor, "platform.refund.approve")
    if not available():
        raise RefundError("not_configured", "Refunds are not set up on this deployment.",
                          status=501)
    refund = fetch_one(
        "SELECT id, refund_uid::text AS uid, organization_id, payment_id, amount_paise, currency, "
        "status, requested_by, mode FROM billing_refunds WHERE refund_uid::text = %s", [uid])
    if refund is None:
        raise RefundError("not_found", "No such refund.", status=404)
    if refund["status"] != "requested":
        raise RefundError("conflict", f"That refund is {refund['status']}, not awaiting a decision.",
                          status=409)
    # Checked here so the refusal is a sentence rather than a silent no-match,
    # and again in the UPDATE below so two people racing cannot both decide.
    if int(refund["requested_by"]) == actor.user_id:
        raise RefundError(
            "self_decision",
            "A refund is approved by somebody other than whoever asked for it. That is the whole "
            "point of the pair.", status=409)

    target = "approved" if approve else "rejected"
    with sensitive.perform(actor, "platform.refund.approve", action="billing.refund_decide",
                           payload={"refund_uid": uid, "decision": target},
                           reason=reason,
                           impact=(f"Returns {refund['amount_paise']} paise to the customer."
                                   if approve else "Refuses the refund. Nothing moves."),
                           organization_id=int(refund["organization_id"]),
                           target_type="refund", target_id=uid, risk="high",
                           password=password, totp=totp) as cur:
        cur.execute(
            """
            UPDATE billing_refunds
               SET status = %s, decided_by = %s, decided_at = NOW(),
                   decision_reason = NULLIF(%s, ''),
                   completed_at = CASE WHEN %s = 'rejected' THEN NOW() ELSE completed_at END
             WHERE refund_uid::text = %s AND status = 'requested' AND requested_by <> %s
            RETURNING id
            """,
            [target, actor.user_id, reason.strip(), target, uid, actor.user_id])
        decided = cur.fetchone()
        if decided is None:
            raise RefundError("conflict", "That refund was decided by somebody else first.",
                              status=409)
        _event(cur, int(decided["id"]), target, actor.user_id, reason.strip()[:500])
        authz_audit.change(cur, actor, "PLATFORM_REFUND_APPROVED" if approve
                           else "PLATFORM_REFUND_REJECTED",
                           organization_id=int(refund["organization_id"]), resource_type="refund",
                           resource_id=uid, action="platform.refund.approve", reason=reason,
                           previous={"status": "requested"}, new={"status": target})
    if not approve:
        return {"uid": uid, "status": "rejected"}
    return {"uid": uid, **execute(uid)}


def execute(uid: str) -> dict[str, Any]:
    """Tell the provider. Safe to call again on an approved refund.

    Not a capability of its own: it is the second half of an approval that has
    already happened, and a refund nobody may execute is a refund nobody
    approved. It is separated only so the network call happens outside a
    transaction, and so a provider error leaves something retryable.
    """
    if not available():
        raise RefundError("not_configured", "Refunds are not set up on this deployment.",
                          status=501)
    # Claim it: approved -> processing, once. A second caller finds nothing.
    with db_cursor(commit=True) as cur:
        cur.execute(
            "UPDATE billing_refunds SET status = 'processing', sent_at = NOW() "
            "WHERE refund_uid::text = %s AND status = 'approved' "
            "RETURNING id, payment_id, organization_id, amount_paise, idempotency_key, mode",
            [uid])
        claimed = cur.fetchone()
        if claimed is None:
            current = fetch_one("SELECT status FROM billing_refunds WHERE refund_uid::text = %s",
                                [uid])
            if current is None:
                raise RefundError("not_found", "No such refund.", status=404)
            if current["status"] == "processing":
                raise RefundError(
                    "in_flight",
                    "That refund has already been sent and the provider's answer is not known yet. "
                    "Check it with the provider before trying again — the money may have moved.",
                    status=409)
            return {"status": current["status"], "sent": False}
        _event(cur, int(claimed["id"]), "sent", None, f"{claimed['amount_paise']} paise")
    payment = fetch_one("SELECT provider_payment_id FROM billing_payments WHERE id = %s",
                        [claimed["payment_id"]])

    try:
        answer = get_provider().refund_payment(
            str(payment["provider_payment_id"]), amount_paise=int(claimed["amount_paise"]),
            idempotency_key=str(claimed["idempotency_key"]),
            notes={"refund_uid": uid})
    except ProviderError as exc:
        # Retryable means the request may not have arrived. Either way the row
        # stays `processing` and says what happened: this is the one place where
        # guessing would risk refunding twice.
        # A non-retryable error is the provider saying no: that is an answer,
        # and the refund failed. A retryable one means the request may or may
        # not have arrived, so the row stays `processing` and a person finds
        # out. This is the one place where guessing risks refunding twice.
        settled = not exc.retryable
        with db_cursor(commit=True) as cur:
            refund_id = _id_of(cur, uid)
            if settled:
                cur.execute(
                    "UPDATE billing_refunds SET status = 'failed', completed_at = NOW(), "
                    "last_error = %s WHERE refund_uid::text = %s AND status = 'processing'",
                    [str(exc)[:500], uid])
            else:
                cur.execute("UPDATE billing_refunds SET last_error = %s "
                            "WHERE refund_uid::text = %s", [str(exc)[:500], uid])
            _event(cur, refund_id, "provider_error", None,
                   f"{'refused' if settled else 'unresolved'}: {str(exc)[:300]}")
        log.warning("refund %s provider error (retryable=%s): %s", uid, exc.retryable, exc)
        return {"status": "failed" if settled else "processing", "sent": True,
                "error": "The provider refused the refund." if settled
                         else "The provider did not answer. Check with them before retrying.",
                "retryable": exc.retryable}

    mapped = PROVIDER_STATUS.get((answer.status or "").lower(), "processing")
    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            UPDATE billing_refunds
               SET status = %s, provider_refund_id = %s,
                   completed_at = CASE WHEN %s IN ('refunded', 'failed') THEN NOW() ELSE NULL END,
                   last_error = NULL
             WHERE refund_uid::text = %s AND status = 'processing'
            RETURNING id, organization_id, amount_paise
            """,
            [mapped, answer.id, mapped, uid])
        row = cur.fetchone()
        if row is None:
            return {"status": mapped, "sent": True}
        _event(cur, int(row["id"]), mapped, None, f"provider said {answer.status}")
        if mapped == "refunded":
            _mark_payment(cur, int(claimed["payment_id"]))
            # The customer is told. A refund they were not told about looks
            # like a mistake in their own books.
            notify_security(cur, "refund_issued", organization_id=int(row["organization_id"]),
                            roles=("owner",), actor_name="Madhav.ai")
        authz_audit.change(cur, None, "PLATFORM_REFUND_COMPLETED" if mapped == "refunded"
                           else "PLATFORM_REFUND_FAILED",
                           organization_id=int(row["organization_id"]), resource_type="refund",
                           resource_id=uid, action="platform.refund.approve",
                           new={"status": mapped, "provider_refund_id": answer.id,
                                "provider_status": answer.status})
    return {"status": mapped, "sent": True, "provider_refund_id": answer.id,
            "provider_status": answer.status}


def _mark_payment(cur, payment_id: int) -> None:
    """Mark the payment refunded once everything on it has been returned.

    Partially refunded is not a status `billing_payments` has, and inventing one
    would mean a migration to a table the commercial layer already depends on.
    So the payment reads `captured` until the whole of it is back, and the
    refund rows are what say how much has gone.
    """
    cur.execute(
        "SELECT amount_paise, (SELECT COALESCE(sum(r.amount_paise), 0) FROM billing_refunds r "
        "WHERE r.payment_id = billing_payments.id AND r.status = 'refunded') AS returned "
        "FROM billing_payments WHERE id = %s FOR UPDATE", [payment_id])
    row = cur.fetchone()
    if row and int(row["returned"]) >= int(row["amount_paise"]):
        cur.execute("UPDATE billing_payments SET status = 'refunded' WHERE id = %s", [payment_id])


def _id_of(cur, uid: str) -> int:
    cur.execute("SELECT id FROM billing_refunds WHERE refund_uid::text = %s", [uid])
    return int(cur.fetchone()["id"])


def _event(cur, refund_id: int, event: str, actor_id: int | None, detail: str | None) -> None:
    cur.execute(
        "INSERT INTO billing_refund_events (refund_id, event, detail, actor_id) "
        "VALUES (%s, %s, NULLIF(%s, ''), %s)", [refund_id, event, detail or "", actor_id])


def _tell_operators(cur, uid: str, payment: dict[str, Any], amount: int) -> None:
    """Tell the staff there is a refund to decide. Best effort, and no customer
    name in it — a notification reaches a phone."""
    try:
        from Backend.notifications import operator

        operator.notify_operator(cur, "refund_requested", severity="warning",
                                 detail=f"{amount} paise, {payment['mode']} mode.",
                                 entity_type="refund", entity_uid=uid)
    except Exception:  # noqa: BLE001 - never fail the request over a notice
        log.debug("refund %s: operators not notified", uid)


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------

def listing(*, status: str | None = None, organization_uid: str | None = None,
            limit: int = 50) -> list[dict[str, Any]]:
    if not available():
        return []
    return fetch_all(
        """
        SELECT r.refund_uid::text AS uid, r.amount_paise, r.currency, r.status, r.mode,
               r.reason, r.requested_at, r.decided_at, r.completed_at, r.last_error,
               o.name AS organization, o.org_uid::text AS organization_uid,
               p.provider_payment_id, req.email AS requested_by, dec.email AS decided_by
          FROM billing_refunds r
          JOIN organizations o ON o.id = r.organization_id
          JOIN billing_payments p ON p.id = r.payment_id
          LEFT JOIN app_users req ON req.id = r.requested_by
          LEFT JOIN app_users dec ON dec.id = r.decided_by
         WHERE (%s::text IS NULL OR r.status = %s)
           AND (%s::text IS NULL OR o.org_uid::text = %s)
         ORDER BY r.requested_at DESC
         LIMIT %s
        """,
        [status, status, organization_uid, organization_uid, max(1, min(limit, 200))])


def detail(uid: str) -> dict[str, Any] | None:
    if not available():
        return None
    row = fetch_one(
        """
        SELECT r.id, r.refund_uid::text AS uid, r.amount_paise, r.currency, r.status, r.mode,
               r.provider, r.reason, r.decision_reason, r.requested_at, r.decided_at,
               r.sent_at, r.completed_at, r.provider_refund_id, r.last_error,
               o.name AS organization, o.org_uid::text AS organization_uid,
               p.provider_payment_id, p.amount_paise AS payment_paise,
               req.email AS requested_by, dec.email AS decided_by
          FROM billing_refunds r
          JOIN organizations o ON o.id = r.organization_id
          JOIN billing_payments p ON p.id = r.payment_id
          LEFT JOIN app_users req ON req.id = r.requested_by
          LEFT JOIN app_users dec ON dec.id = r.decided_by
         WHERE r.refund_uid::text = %s
        """,
        [uid])
    if row is None:
        return None
    refund_id = row.pop("id")
    events = fetch_all(
        "SELECT e.event, e.detail, e.created_at, u.email AS actor FROM billing_refund_events e "
        "LEFT JOIN app_users u ON u.id = e.actor_id WHERE e.refund_id = %s ORDER BY e.id",
        [refund_id])
    return {**row, "events": events}
