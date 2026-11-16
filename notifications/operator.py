"""Telling the Madhav.ai staff that something needs them.

    operator.notify_operator(cur, "approval_requested", severity="warning",
                             detail="billing.refund is waiting for an approval.")

`notifications/security.py` tells a *customer's* owners that something
security- or billing-relevant happened to their workspace. This is the mirror
image: it tells *our* staff that something on the platform needs a decision.
Nothing told anyone before, which is why the compliance register lists the
monitoring controls as gaps.

## Why this needs no new notification type

The separation the specification asks for — internal operational alerts kept
apart from customer-facing messages — is already achieved by the
**organization**, not by a type. These rows are written against the platform
context (`org_type = 'platform'`), which has no members and which
`context_is_usable` refuses to let anyone work inside. No customer can read
them, because no customer is in it.

So the type stays `system`. Adding an `operator` type would mean widening a
CHECK in two places in `schema/notifications.sql`, adding a matching entry to
the frontend's `NOTIFICATION_TYPES`, and keeping `contract-check.mjs` happy
about all three — a three-way coupling bought for nothing.

## Recipients are named, not derived

`notify_security` finds recipients by querying organization members for a role.
The platform context deliberately has none, so that path would find nobody.
Here the recipients are the rows of `platform_staff`, looked up directly.

## The text is fixed, like its neighbour

A notice names an action, a severity and an opaque reference. It never carries
a matter, a client, a document name or any customer content — the same rule
`notifications/security.py` keeps, and for the same reason: a notification is
the least protected surface in the system, and it reaches a phone.
"""
from __future__ import annotations

import logging
from typing import Any, Iterable

log = logging.getLogger(__name__)

#: kind -> (title, body). Fixed text. `detail` may add an operational
#: sentence — a count, an action name, a reference — never customer content.
KINDS: dict[str, tuple[str, str]] = {
    "approval_requested": ("An action is waiting for approval",
                           "Someone has asked for a second person to agree to an action."),
    "approval_decided": ("An approval was decided",
                         "A request you raised has been approved or rejected."),
    "elevation_requested": ("Someone has asked for a privilege",
                            "A member of staff has asked to borrow a capability."),
    "elevation_granted": ("A privilege was granted",
                          "A capability was borrowed. It expires on its own."),
    "staff_role_changed": ("Staff access changed",
                           "Someone's platform role or capabilities were changed."),
    "break_glass_used": ("Emergency access was used",
                         "An emergency support grant was activated and needs review."),
    "incident_raised": ("An incident was raised",
                        "A service problem has been recorded and needs an owner."),
    "incident_escalated": ("An incident was escalated",
                           "An incident has grown in severity or is unresolved."),
    "job_failures": ("Background work is failing",
                     "A number of jobs have failed in a short window."),
    "payment_exception": ("A payment needs reconciling",
                          "A provider event and our own record disagree."),
    "refund_requested": ("A refund is waiting for a second person",
                         "Somebody has asked for money to be returned. It cannot be approved by "
                         "whoever asked."),
    "seat_capacity": ("An organization is at its seat limit",
                      "Further activations in that workspace will be refused."),
    "backup_overdue": ("A backup is overdue",
                       "A backup target has no recent successful run on record."),
    "privacy_due": ("A privacy request is approaching its deadline",
                    "A data-subject request is due soon."),
}


def staff_user_ids() -> list[int]:
    """Everyone who is Madhav.ai staff. The recipients of an operator notice."""
    from Backend.db import fetch_all

    try:
        rows = fetch_all("SELECT user_id FROM platform_staff")
    except Exception:
        return []
    return [int(r["user_id"]) for r in rows if r.get("user_id")]


def notify_operator(cur, kind: str, *, severity: str = "info",
                    detail: str | None = None, link: str | None = None,
                    entity_type: str | None = None, entity_uid: str | None = None,
                    user_ids: Iterable[int] | None = None) -> int:
    """Write an operator notice. Returns how many were written.

    Best effort, and written in the caller's transaction — the same bargain
    `notify_security` makes. If the action rolls back the notice goes with it;
    if the notice cannot be written the action still stands, because an
    operator being told is less important than the thing being done correctly.

    `severity` is carried in the body rather than a column: the notifications
    table has no severity, and inventing one would mean a migration and a
    frontend change for something a word conveys.
    """
    spec = KINDS.get(kind)
    if spec is None:
        log.debug("unknown operator notification kind %r", kind)
        return 0
    title, body = spec
    if severity in ("warning", "critical"):
        title = f"{severity.capitalize()}: {title}"
    if detail:
        body = f"{body} ({detail})"

    recipients = [int(u) for u in (user_ids or staff_user_ids()) if u]
    if not recipients:
        # Nobody is staff yet, or `platform_staff` is not installed. Nothing to
        # do, and not a failure: a deployment with no staff has no operator.
        return 0

    try:
        from Backend.authz.contexts import platform_context_id

        org_id = platform_context_id()
    except Exception:
        log.debug("operator notice %r: no platform context", kind)
        return 0

    href = link or "/command-center"
    written = 0
    try:
        for user_id in recipients:
            cur.execute(
                """
                INSERT INTO notifications (organization_id, user_id, type, title, body, href,
                                           entity_type, entity_uid)
                VALUES (%s, %s, 'system', %s, %s, %s, %s, %s)
                """,
                [org_id, user_id, title, body, href, entity_type, entity_uid],
            )
            written += 1
    except Exception as exc:  # noqa: BLE001 - never fail the action being described
        log.debug("operator notice %r not written: %s", kind, exc)
        return 0
    return written
