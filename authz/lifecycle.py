"""The organization's own lifecycle — separate from billing, separate from data.

    transition(cur, org_id, target, actor=..., reason=...)  -> dict
    assert_transition(current, target)                      -> None | LifecycleError

    provisioning ──► ready ──► active ──► suspended ──► archived ──► terminated
         │                        ▲          │            │
         └─► provisioning_failed  └──────────┘◄───────────┘

Why this is not the subscription's status: a firm can be perfectly paid up and
still be suspended for abuse, and a firm whose card failed is still an active
organization whose people can read their matters. Conflating the two is how a
billing problem turns into "the firm cannot open its own case file".

What a state means:

* **provisioning** — being created. `context_is_usable` is false, so a
  half-built organization never looks active to anyone.
* **provisioning_failed** — a step failed. Still unusable, and resumable.
* **ready** — provisioned, not yet handed over. Usable by its members.
* **active** — normal.
* **suspended** — nobody may work in it. Reversible, and no data is touched.
* **archived** — closed by agreement. Reversible. Retention decides, separately
  and later, whether anything is ever deleted.
* **terminated** — the end of the relationship. Still no deletion: that is the
  retention lifecycle's business, and a legal hold outranks it.

Every transition is audited with its actor and reason, and bumps the
organization's authz version so it takes effect on the next request.
"""
from __future__ import annotations

from typing import Any

from Backend.authz import audit as authz_audit
from Backend.authz.principal import Principal, bump_versions

STATES: tuple[str, ...] = ("provisioning", "provisioning_failed", "ready", "active",
                           "suspended", "archived", "terminated")

#: What may follow what. Anything not listed is refused before any write.
TRANSITIONS: dict[str, frozenset[str]] = {
    "provisioning": frozenset({"ready", "active", "provisioning_failed", "terminated"}),
    "provisioning_failed": frozenset({"provisioning", "ready", "active", "terminated"}),
    "ready": frozenset({"active", "suspended", "archived", "terminated"}),
    "active": frozenset({"suspended", "archived", "terminated"}),
    "suspended": frozenset({"active", "archived", "terminated"}),
    "archived": frozenset({"active", "terminated"}),
    "terminated": frozenset(),
}

#: The audit event each state change is recorded as.
_EVENTS = {
    "provisioning": "ORGANIZATION_PROVISIONING",
    "provisioning_failed": "ORGANIZATION_PROVISIONING_FAILED",
    "ready": "ORGANIZATION_READY",
    "active": "ORGANIZATION_ACTIVATED",
    "suspended": "ORGANIZATION_SUSPENDED",
    "archived": "ORGANIZATION_ARCHIVED",
    "terminated": "ORGANIZATION_TERMINATED",
}


class LifecycleError(Exception):
    """An illegal transition, refused before anything was written."""


def assert_transition(current: str | None, target: str) -> None:
    current = current or "active"
    if target not in STATES:
        raise LifecycleError(f"Unknown organization state '{target}'.")
    if current == target:
        return                      # idempotent: asking for the state it is in is a no-op
    if target not in TRANSITIONS.get(current, frozenset()):
        raise LifecycleError(f"An organization cannot go from {current} to {target}.")


def current_state(cur, org_id: int) -> str:
    cur.execute("SELECT lifecycle_state FROM organizations WHERE id = %s FOR UPDATE", [org_id])
    row = cur.fetchone()
    if row is None:
        raise LifecycleError("Unknown organization.")
    return row.get("lifecycle_state") or "active"


def transition(cur, org_id: int, target: str, *, actor: Principal | None = None, reason: str = "",
               audit: bool = True) -> dict[str, Any]:
    """Move the organization to `target` in the caller's transaction.

    Idempotent: moving to the state it is already in writes nothing and reports
    `changed: False`, so a retried provisioning step is safe.
    """
    previous = current_state(cur, org_id)
    assert_transition(previous, target)
    if previous == target:
        return {"organization_id": org_id, "previous": previous, "state": target, "changed": False}
    cur.execute(
        """
        UPDATE organizations
           SET lifecycle_state = %s, lifecycle_reason = %s, lifecycle_changed_at = NOW(),
               lifecycle_changed_by = %s
         WHERE id = %s
        """,
        [target, reason or None, actor.user_id if actor else None, org_id],
    )
    if audit:
        authz_audit.change(cur, actor, _EVENTS.get(target, "ORGANIZATION_LIFECYCLE_CHANGED"),
                           organization_id=org_id, resource_type="organization",
                           action="org.manage", reason=reason or None,
                           previous={"lifecycle_state": previous}, new={"lifecycle_state": target})
    # Sessions are not revoked here: a suspended organization already refuses
    # every request through `context_is_usable`, and revoking would also throw
    # the person out of their own Personal workspace.
    bump_versions(cur, f"org:{org_id}")
    return {"organization_id": org_id, "previous": previous, "state": target, "changed": True}
