"""One door for a sensitive staff action: capability, step-up, approval, audit.

    with sensitive.perform(actor, "platform.users.suspend",
                           action="users.suspend", payload={"user_uid": uid},
                           reason=reason, impact="They cannot sign in.",
                           password=password) as cur:
        ...do the work using cur...

## Why this exists

A sensitive Command Center action has to clear three gates, and they are
enforced in three different modules: the engine decides whether the person may
do it at all (`authz/guard.py`), `security/stepup.py` decides whether they have
just proved they are themselves, and `governance/approvals.py` decides whether a
second person has agreed. The registry says which actions need which.

Three gates in every handler is three chances to forget one, and the one that
gets forgotten is never the first. So handlers do not call them. They call this,
which reads the registry and applies whatever that action requires — and
`scratchpad/directory_check.py` reads the source to check that every sensitive
route goes through here rather than round it.

## The order, and why it is this order

1. **Capability.** Cheapest refusal, and the one that leaks least: somebody
   without the permission learns nothing about what the action would have done.
2. **Approval.** Before the credential, deliberately. The first attempt at an
   action needing two people *raises the request* and stops; asking for a
   password first would collect a credential for something that cannot run yet,
   and the person would have to give it again when the approval arrived.
3. **Step-up**, inside the work's own transaction, so the proof is spent by the
   change it authorized. It cannot be spent for work that rolled back, and the
   work cannot happen with the proof unspent.
4. **The work**, in that same transaction, with the approval consumed in it too.

## The payload is the contract

An approval is bound to the exact payload, re-hashed by the database over what
is about to run. So `payload` must be the decided facts of the action and
nothing else — not the credentials, not a timestamp, not anything that differs
between the attempt that raised the request and the attempt that carries it
out. One byte different and the approval does not match, which is the point:
"approved" means approved for *this*, not for something like it.
"""
from __future__ import annotations

import logging
from contextlib import contextmanager
from typing import Any, Iterator

from Backend.authz import guard, registry
from Backend.authz.principal import Principal
from Backend.db import db_cursor
from Backend.governance import approvals
from Backend.security import stepup

log = logging.getLogger(__name__)


@contextmanager
def perform(actor: Principal, capability: str, *, action: str, payload: dict[str, Any],
            reason: str = "", impact: str = "", organization_id: int | None = None,
            target_type: str | None = None, target_id: str | None = None,
            risk: str = "normal", password: str | None = None,
            totp: str | None = None) -> Iterator[Any]:
    """Clear every gate this capability requires, then yield the work's cursor.

    Raises `AccessDenied` (403), `StepUpRequired` (403) or `ApprovalRequired`
    (409) — each of which the application turns into a response that tells the
    caller what to do next, rather than a bare refusal.
    """
    guard.require_capability(capability, who=actor)

    approval = approvals.guard(actor, action, payload, capability=capability,
                               reason=reason, impact=impact, organization_id=organization_id,
                               target_type=target_type, target_id=target_id, risk=risk)

    needs_step_up = capability in registry.PLATFORM_STEP_UP
    with db_cursor(commit=True) as cur:
        if needs_step_up:
            stepup.require(actor, capability, password=password, totp=totp, cur=cur)
        if approval.get("uid"):
            approvals.consume(cur, approval["uid"], actor, action, payload)
        yield cur


def gate(actor: Principal, capability: str) -> None:
    """The capability check on its own, before anything else is said.

    For a handler that has to tell the caller something about the deployment —
    "that schema file is not applied", answered 501 — before it reaches
    `perform`. Without this the refusal order inverts: somebody with no
    permission learns which files are missing, which is the opposite of what
    the ordering in `perform` is for.

    Calling it and then `perform` checks the capability twice. That is a
    dictionary lookup against a cached grant set, and the alternative is every
    such handler getting the order right from memory.
    """
    guard.require_capability(capability, who=actor)


def requirements(capability: str) -> dict[str, Any]:
    """What this capability demands, for a screen to ask for it up front.

    A person told only "403" after filling in a form learns nothing; a screen
    that knows a password will be wanted can ask for it in the same breath as
    the reason.
    """
    return {
        "capability": capability,
        "step_up": capability in registry.PLATFORM_STEP_UP,
        "approval": capability in registry.PLATFORM_NEEDS_APPROVAL,
        "step_up_configured": stepup.available(),
        "approvals_configured": approvals.available(),
    }
