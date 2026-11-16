"""The second person.

    approval = approvals.guard(actor, "billing.refund", payload)      # 409 first time
    with db_cursor(commit=True) as cur:
        approvals.consume(cur, approval["uid"], actor, "billing.refund", payload)
        billing.refund_execute(cur, payload)
        audit.write(cur, "BILLING_REFUND_EXECUTED", ...)

Some actions should not rest on one person's judgement: a refund, suspending a
customer, handing someone else a privilege, erasing data. This is the mechanism
that makes "someone else agreed" a fact rather than a promise.

## Generalized from something that already works

`support/service.py` has carried a two-person rule in production — a request,
an approval by a *different* person, a reason, a scope and an expiry, with the
no-self-approval rule enforced in Python, in the UPDATE's WHERE clause, and in
a table CHECK. This is the same shape, widened to any action, with one thing
added: the approval is bound to the **exact** payload.

## Four things make an approval mean something

1. **The approver is not the requester.** Checked here, checked again in the
   UPDATE's WHERE clause, and refused by a table CHECK. Three layers, because a
   separation-of-duties rule that lives only in application code is one
   refactor away from being gone.
2. **The approval is bound to the exact action.** `payload_hash` is a
   *generated* column, so no code path can store a hash that disagrees with its
   payload, and a trigger freezes the subject columns outright — the payload
   cannot be edited at all. A different action is a different request.
3. **It expires**, and the expiry is in the WHERE clause of every lookup, never
   left to a sweeper. The reason is `support/service.py::live_grant`'s: a
   sweeper that never runs must not extend an approval.
4. **It is spent once**, in the same transaction as the work it authorized, so
   it can never be spent for work that rolled back nor the work happen with the
   approval unspent.

## What this is not

Not an authorization. `guard.require_capability` still decides whether the
caller may take the action at all, and it runs first. An approval on its own
permits nothing.
"""
from __future__ import annotations

import json
from typing import Any

from Backend.authz import registry
from Backend.authz.principal import Principal
from Backend.db import db_cursor, fetch_all, fetch_one, table_exists

#: How long an unanswered request stays answerable. Long enough for a colleague
#: in another timezone, short enough that nobody approves last week's action.
DEFAULT_TTL_HOURS = 24
MAX_TTL_HOURS = 168

RISKS = ("low", "normal", "high", "critical")
OPEN = "requested"


class ApprovalError(Exception):
    def __init__(self, code: str, message: str, *, status: int = 422):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


class ApprovalRequired(Exception):
    """The action needs a second person. Carries what is being waited on.

    Raised by `guard()` the first time an action is attempted. It is not an
    error in the usual sense — it is the mechanism: the first call *raises the
    request*, and the frontend shows the person what it is now waiting for.
    """

    def __init__(self, approval: dict[str, Any]):
        super().__init__("This action needs a second person's approval.")
        self.approval = approval
        self.code = "approval_required"
        self.status = 409


def available() -> bool:
    """Whether this deployment has the approvals table.

    Without `platform_governance.sql` there is nowhere to record an approval.
    `guard()` then **refuses** the action rather than waving it through: an
    action the specification says needs two people must not become a one-person
    action because a table is missing.
    """
    return table_exists("approval_requests")


def needs_approval(capability: str) -> bool:
    """Whether this capability's actions require a second person.

    Read from the registry, so the policy lives with the vocabulary rather than
    being rediscovered in each handler.
    """
    return capability in registry.PLATFORM_NEEDS_APPROVAL


def _canonical(payload: Any) -> str:
    """The payload as PostgreSQL will store it, so the hash computed here and
    the generated column agree.

    `jsonb` sorts keys and normalises whitespace on storage; `json.dumps` with
    sorted keys and compact separators is not byte-identical to that, so this
    is **not** used to compute a hash locally. The hash is only ever computed by
    the database. This exists to send a stable payload.
    """
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)


def request(actor: Principal, action: str, payload: dict[str, Any], *,
            capability: str, reason: str, impact: str,
            organization_id: int | None = None,
            target_type: str | None = None, target_id: str | None = None,
            risk: str = "normal", ttl_hours: int | None = None) -> dict[str, Any]:
    """Raise a request for someone else to agree to.

    The reason is required and has a floor, because "approved" with no stated
    reason is a rubber stamp, and the audit trail is read by people who were not
    in the room.
    """
    if not available():
        raise ApprovalError("not_configured",
                            "Approvals are not set up on this deployment.", status=501)
    reason = (reason or "").strip()
    if len(reason) < 20:
        raise ApprovalError("invalid", "Describe why in at least 20 characters.")
    impact = (impact or "").strip()
    if not impact:
        raise ApprovalError("invalid", "Say what this will do, so the approver can weigh it.")
    if risk not in RISKS:
        raise ApprovalError("invalid", f"Risk must be one of {', '.join(RISKS)}.")
    hours = max(1, min(int(ttl_hours or DEFAULT_TTL_HOURS), MAX_TTL_HOURS))

    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            INSERT INTO approval_requests
                (capability, action, payload, target_type, target_id, organization_id,
                 requested_by, reason, impact_summary, risk, status, expires_at)
            VALUES (%s, %s, %s::jsonb, %s, %s, %s, %s, %s, %s, %s, 'requested',
                    NOW() + make_interval(hours => %s))
            RETURNING approval_uid::text AS uid, payload_hash, expires_at, status
            """,
            [capability, action, _canonical(payload), target_type, target_id,
             organization_id, actor.user_id, reason, impact, risk, hours],
        )
        row = cur.fetchone()
        cur.execute(
            "INSERT INTO approval_events (approval_id, event, actor_id, detail) "
            "SELECT id, 'requested', %s, %s FROM approval_requests WHERE approval_uid::text = %s",
            [actor.user_id, reason[:500], row["uid"]],
        )
        _notify_approvers(cur, action, row["uid"], risk)
    return {"uid": row["uid"], "status": row["status"], "action": action,
            "payload_hash": row["payload_hash"], "expires_at": row["expires_at"],
            "awaiting": "a second person's approval"}


def _notify_approvers(cur, action: str, uid: str, risk: str) -> None:
    """Tell the staff there is something to decide. Best effort.

    A request nobody is told about waits forever, which in practice means the
    requester does it some other way. Failure here must not roll back the
    request itself, so it is caught.
    """
    try:
        from Backend.notifications import operator

        operator.notify_operator(cur, "approval_requested",
                                 severity="warning" if risk in ("high", "critical") else "info",
                                 detail=f"{action} is waiting for an approval.",
                                 entity_type="approval", entity_uid=uid)
    except Exception:
        pass


def decide(actor: Principal, uid: str, *, approve: bool, reason: str | None = None) -> dict[str, Any]:
    """Approve or reject someone else's request. Never your own.

    The caller must hold `platform.approvals.decide` **and** the capability the
    action itself needs — a general approver should not be able to wave through
    a refund they could not issue. Both are checked by the caller's route; this
    enforces the part the route cannot: that the decider is a different person,
    and that the request is still open and unexpired.
    """
    if not available():
        raise ApprovalError("not_configured", "Approvals are not set up.", status=501)
    with db_cursor(commit=True) as cur:
        cur.execute(
            "SELECT id, requested_by, status, capability, action FROM approval_requests "
            "WHERE approval_uid::text = %s FOR UPDATE",
            [uid],
        )
        found = cur.fetchone()
        if found is None:
            raise ApprovalError("not_found", "No such approval request.", status=404)
        if int(found["requested_by"]) == int(actor.user_id or 0):
            # Also refused by the table's CHECK and by the UPDATE below. Said
            # here so the person gets a sentence rather than a constraint name.
            raise ApprovalError("self_approval",
                                "You cannot decide your own request.", status=403)
        # The decision itself is a compare-and-set: the WHERE carries the
        # status, the expiry and the no-self-approval test, so a stale or
        # concurrent attempt changes nothing instead of changing the wrong row.
        cur.execute(
            """
            UPDATE approval_requests
               SET status = %s, decided_by = %s, decided_at = NOW(), decision_reason = %s
             WHERE id = %s AND status = 'requested'
               AND expires_at > NOW() AND requested_by <> %s
            RETURNING approval_uid::text AS uid, status, decided_at
            """,
            ["approved" if approve else "rejected", actor.user_id, (reason or "").strip() or None,
             found["id"], actor.user_id],
        )
        row = cur.fetchone()
        if row is None:
            raise ApprovalError("not_open",
                                "That request is no longer open — it may have expired or "
                                "already been decided.", status=409)
        cur.execute(
            "INSERT INTO approval_events (approval_id, event, actor_id, detail) VALUES (%s, %s, %s, %s)",
            [found["id"], "approved" if approve else "rejected", actor.user_id,
             (reason or "")[:500] or None],
        )
    return {"uid": row["uid"], "status": row["status"], "decided_at": row["decided_at"]}


def find(actor: Principal, action: str, payload: dict[str, Any]) -> dict[str, Any] | None:
    """An approved, unspent, unexpired approval for exactly this action.

    The payload is matched by letting the database recompute the hash over what
    the caller is about to run and comparing it with the stored generated
    column. Nothing is compared in Python, so a difference in how this process
    serializes JSON cannot make a mismatched payload look like a match.
    """
    if not available():
        return None
    return fetch_one(
        """
        SELECT approval_uid::text AS uid, id, status, expires_at, decided_by
        FROM approval_requests
        WHERE action = %s
          AND status = 'approved'
          AND executed_at IS NULL
          AND expires_at > NOW()
          AND requested_by = %s
          AND payload_hash = encode(sha256(convert_to(
                  %s || E'\\x1f' || (%s::jsonb)::text, 'UTF8')), 'hex')
        ORDER BY id DESC
        LIMIT 1
        """,
        [action, actor.user_id, action, _canonical(payload)],
    )


def guard(actor: Principal, action: str, payload: dict[str, Any], *,
          capability: str, reason: str = "", impact: str = "",
          organization_id: int | None = None,
          target_type: str | None = None, target_id: str | None = None,
          risk: str = "normal") -> dict[str, Any]:
    """The one call a handler makes. Returns the approval, or raises.

    * An approved, unspent approval for exactly this payload → returned.
    * None yet → the request is raised and `ApprovalRequired` is thrown, which
      the route turns into a 409 telling the person what it is waiting for.

    So the first attempt starts the process and the second, with the same
    payload, completes it. The handler does not branch.
    """
    if not needs_approval(capability):
        return {"uid": None, "status": "not_required"}
    if not available():
        # Fail closed. An action the policy says needs two people must not
        # become a one-person action because a table is missing.
        raise ApprovalError(
            "not_configured",
            "This action needs a second person's approval, and approvals are not set up "
            "on this deployment.", status=501)
    found = find(actor, action, payload)
    if found is not None:
        return {"uid": found["uid"], "status": "approved"}
    raised = request(actor, action, payload, capability=capability,
                     reason=reason or "Requested from the Command Center.",
                     impact=impact or f"Runs {action}.",
                     organization_id=organization_id, target_type=target_type,
                     target_id=target_id, risk=risk)
    raise ApprovalRequired(raised)


def consume(cur, uid: str, actor: Principal, action: str, payload: dict[str, Any]) -> None:
    """Spend the approval, in the caller's transaction, for exactly this payload.

    Takes the caller's cursor on purpose — the same discipline
    `orchestration/audit.write` uses. The approval is spent in the transaction
    that does the work, so it cannot be spent for work that rolled back, and
    the work cannot happen with the approval unspent.

    The payload is re-hashed by the database over what is *about to run*. One
    byte different and no row matches, and this raises rather than proceeding.
    """
    cur.execute(
        """
        UPDATE approval_requests
           SET status = 'executed', executed_at = NOW()
         WHERE approval_uid::text = %s
           AND status = 'approved'
           AND executed_at IS NULL
           AND expires_at > NOW()
           AND payload_hash = encode(sha256(convert_to(
                   %s || E'\\x1f' || (%s::jsonb)::text, 'UTF8')), 'hex')
        RETURNING id
        """,
        [uid, action, _canonical(payload)],
    )
    row = cur.fetchone()
    if row is None:
        raise ApprovalError(
            "approval_invalid",
            "That approval does not cover this action — it may have expired, already been "
            "used, or the action may have changed since it was approved.", status=409)
    cur.execute(
        "INSERT INTO approval_events (approval_id, event, actor_id) VALUES (%s, 'executed', %s)",
        [row["id"], actor.user_id],
    )


def fail(cur, uid: str, error: str) -> None:
    """Record that an approved action was attempted and did not work.

    Separate from `consume` because "approved and never run" and "approved, run,
    failed" are different facts, and a screen that showed them the same way
    would be lying about what happened.
    """
    cur.execute(
        "UPDATE approval_requests SET status = 'failed', execution_error = %s "
        "WHERE approval_uid::text = %s AND status IN ('approved', 'executed')",
        [error[:1000], uid],
    )


def cancel(actor: Principal, uid: str) -> dict[str, Any]:
    """Withdraw your own open request."""
    if not available():
        raise ApprovalError("not_configured", "Approvals are not set up.", status=501)
    with db_cursor(commit=True) as cur:
        cur.execute(
            "UPDATE approval_requests SET status = 'cancelled' "
            "WHERE approval_uid::text = %s AND requested_by = %s AND status = 'requested' "
            "RETURNING approval_uid::text AS uid, status",
            [uid, actor.user_id],
        )
        row = cur.fetchone()
        if row is None:
            raise ApprovalError("not_open", "That request is not open, or is not yours.", status=409)
    return {"uid": row["uid"], "status": row["status"]}


def listing(*, status: str | None = None, mine_as: int | None = None,
            organization_id: int | None = None, limit: int = 50) -> list[dict[str, Any]]:
    """Open requests, newest first. The operational inbox reads this.

    A request past its expiry is reported as `expired` whether or not anything
    has swept it, because that is what it is.
    """
    if not available():
        return []
    where = ["1 = 1"]
    params: list[Any] = []
    if status:
        where.append("status = %s")
        params.append(status)
    if mine_as is not None:
        where.append("requested_by = %s")
        params.append(mine_as)
    if organization_id is not None:
        where.append("organization_id = %s")
        params.append(organization_id)
    params.append(max(1, min(limit, 200)))
    rows = fetch_all(
        f"""
        SELECT approval_uid::text AS uid, capability, action, target_type, target_id,
               organization_id, requested_by, reason, risk,
               CASE WHEN status = 'requested' AND expires_at <= NOW() THEN 'expired' ELSE status END
                   AS status,
               decided_by, decided_at, decision_reason, executed_at, execution_error,
               expires_at, created_at
        FROM approval_requests
        WHERE {' AND '.join(where)}
        ORDER BY id DESC
        LIMIT %s
        """,
        params,
    )
    return rows


def detail(uid: str) -> dict[str, Any] | None:
    """One request and its own history.

    The payload is included: an approver cannot weigh an action they cannot
    see. It carries no customer content — a target is an opaque id, which is
    what `target_type` and `target_id` are for.
    """
    if not available():
        return None
    row = fetch_one(
        """
        SELECT approval_uid::text AS uid, capability, action, payload, payload_hash,
               target_type, target_id, organization_id, requested_by, reason, impact_summary,
               risk,
               CASE WHEN status = 'requested' AND expires_at <= NOW() THEN 'expired' ELSE status END
                   AS status,
               decided_by, decided_at, decision_reason, executed_at, execution_ref,
               execution_error, expires_at, created_at, id
        FROM approval_requests WHERE approval_uid::text = %s
        """,
        [uid],
    )
    if row is None:
        return None
    row["events"] = fetch_all(
        "SELECT event, actor_id, detail, created_at FROM approval_events "
        "WHERE approval_id = %s ORDER BY id",
        [row.pop("id")],
    )
    return row


def expire_due(cur) -> int:
    """Mark passed-over requests expired. Housekeeping, not enforcement.

    Nothing depends on this running: `expires_at > NOW()` is in the WHERE
    clause of `find`, `decide` and `consume`, so an expired approval is already
    inert. This only makes the inbox tell the truth.
    """
    if not available():
        return 0
    cur.execute(
        "UPDATE approval_requests SET status = 'expired' "
        "WHERE status = 'requested' AND expires_at <= NOW()"
    )
    return cur.rowcount or 0
