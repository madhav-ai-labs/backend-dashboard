"""Security and billing notices: told plainly, and carrying nothing confidential.

    notify_security(cur, kind, organization_id=..., ...)

One function, because the rule that matters is a rule about *content*: a
security notice says what kind of thing happened, who did it (a display name),
and where to look. It never names a matter, a client, a document or a draft. A
notification is delivered to a bell, an email and sometimes a phone, and none
of those is a place for privileged legal information.

So the body text comes from `KINDS` below and nothing else is interpolated into
it except an actor's display name and a count.
`scratchpad/security_notifications_check.py` asserts that against the
fixture's own secret strings, the same way `authz_leakage_check.py` does.

Written in the caller's transaction, so a notice about a change cannot exist
without the change, or the change without the notice.
"""
from __future__ import annotations

import logging
from typing import Any, Iterable

from Backend.config import get_settings
from Backend.messaging import outbox

log = logging.getLogger("madhav.notifications.security")

#: kind -> (notification type, title, body). The body is fixed text: anything
#: variable is the actor's display name, which is appended, or a count.
KINDS: dict[str, tuple[str, str, str]] = {
    "new_login": ("security", "New sign-in to your account",
                  "If this was not you, change your password and review your sessions."),
    "org_invitation": ("security", "You have been invited to a workspace",
                       "Open the invitation to accept or decline it."),
    "membership_changed": ("security", "Your access to a workspace changed",
                           "An administrator changed your membership."),
    "role_changed": ("security", "Your role changed",
                     "An administrator changed what you can do in this workspace."),
    "removed_from_org": ("security", "You were removed from a workspace",
                         "Your own Personal workspace and its contents are unaffected."),
    "member_account_deleted": ("security", "A member deleted their account",
                               "Their membership here has ended. The work they did in this workspace is "
                               "unchanged; matters they were responsible for need someone assigned."),
    "permission_changed": ("security", "Permissions in this workspace changed",
                           "An administrator changed roles, walls or policy here."),
    "seat_limit_reached": ("security", "Every seat is in use",
                           "Nobody else can be invited until a seat is freed or more are added."),
    "support_access": ("security", "Madhav.ai support accessed your workspace",
                       "Limited, time-limited access was granted to help with an issue. No case content is "
                       "readable through it, and your audit log records what was done."),
    "break_glass": ("security", "Emergency support access to your workspace",
                    "Emergency access was activated to deal with an incident. It expires automatically, no "
                    "case content is readable through it, and your audit log records what was done."),
    "export_created": ("security", "A data export was created",
                       "Someone with permission exported data from this workspace."),
    "legal_hold_placed": ("security", "A legal hold was placed",
                          "Material in this workspace is now preserved and cannot be deleted."),
    "legal_hold_released": ("security", "A legal hold was released",
                            "The preservation requirement on that material has been lifted."),
    # Three things the Madhav.ai staff can do to an account that its owner did
    # not ask for. Each one is told to the person it happened to, because an
    # account that stops working without explanation is indistinguishable from
    # an outage — and because an action taken on somebody's account that they
    # are never told about is not an action anybody should be able to take.
    "account_suspended": ("security", "Your account has been suspended",
                          "You cannot sign in while it is suspended. Nothing has been deleted and your "
                          "work is unchanged. Contact support if you believe this is a mistake."),
    "account_reactivated": ("security", "Your account has been reactivated",
                            "You can sign in again. Nothing in your work changed while it was "
                            "suspended."),
    "sessions_revoked": ("security", "You were signed out everywhere",
                         "Every signed-in device was signed out. You can sign in again now. If this "
                         "was not expected, change your password."),
    "ownership_transferred": ("security", "This workspace has a new owner",
                              "Who administers this workspace has changed. Its matters, documents and "
                              "audit history are unchanged."),
    "password_changed": ("security", "Your password was changed",
                         "Other sessions were signed out. If this was not you, reset it and contact support."),
    "two_factor_enabled": ("security", "Two-factor sign-in was turned on",
                           "Signing in to your account now needs a code as well as your password."),
    "two_factor_disabled": ("security", "Two-factor sign-in was turned off",
                            "Your account is now protected by its password alone. If this was not you, "
                            "change your password and turn it back on."),
    "api_key_created": ("security", "A service credential was created",
                        "A credential that can act on this workspace was issued."),
    "refund_issued": ("billing", "A refund has been issued",
                      "The money is on its way back by the route it was paid. How long it takes to "
                      "appear is up to the bank."),
    "plan_changed": ("billing", "Your plan changed",
                     "What this workspace includes has changed."),
    "payment_failed": ("billing", "A payment failed",
                       "This workspace keeps working during the grace period. Please update the payment "
                       "method."),
    "subscription_activated": ("billing", "Your subscription is active",
                               "You have full access to Madhav.ai."),
    "subscription_renewed": ("billing", "Payment received",
                             "Your subscription has been renewed."),
    "subscription_cancelled": ("billing", "Your subscription was cancelled",
                               "Access continues until the end of the paid period, and your data is kept."),
    "subscription_suspended": ("billing", "New work is paused",
                               "Your data is safe, and you can still read and export it."),
    "workspace_restricted": ("billing", "This workspace is read-only",
                             "Existing work stays readable and exportable. Renewing restores full access."),
}

#: Where each kind sends the reader.
LINKS = {
    "security": "/settings/security",
    "billing": "/settings/billing",
}


def notify_security(cur, kind: str, *, organization_id: int, user_ids: Iterable[int] | None = None,
                    roles: tuple[str, ...] = ("owner",), actor_name: str | None = None,
                    link: str | None = None, entity_type: str | None = None,
                    entity_uid: str | None = None, email: bool = True,
                    detail: str | None = None) -> int:
    """Tell people that something security- or billing-relevant happened.

    `user_ids` names the recipients; otherwise everyone in the organization
    holding one of `roles` is told. Returns how many notices were written.

    Best-effort by design — like every other producer in this file's
    neighbourhood, a notification failing must not fail the action it describes.
    But it is written in the caller's transaction, so if the action rolls back
    the notice goes with it.
    """
    spec = KINDS.get(kind)
    if spec is None:
        log.debug("unknown security notification kind %r", kind)
        return 0
    type_, title, body = spec
    if actor_name:
        body = f"{body} Done by {actor_name}."
    if detail:
        # Only ever a count or a state word — never a resource title. Callers
        # pass things like "3 members" or "read-only".
        body = f"{body} ({detail})"
    href = link or LINKS.get(type_, "/notifications")
    try:
        if user_ids is not None:
            recipients = [int(u) for u in user_ids if u]
            for user_id in recipients:
                cur.execute(
                    """
                    INSERT INTO notifications (organization_id, user_id, type, title, body, href,
                                               entity_type, entity_uid)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                    """,
                    [organization_id, user_id, type_, title, body, href, entity_type, entity_uid])
            written = len(recipients)
        else:
            cur.execute(
                """
                INSERT INTO notifications (organization_id, user_id, type, title, body, href,
                                           entity_type, entity_uid)
                SELECT %s, m.user_id, %s, %s, %s, %s, %s, %s
                FROM organization_members m LEFT JOIN authz_roles r ON r.id = m.role_id
                WHERE m.organization_id = %s AND m.status = 'active'
                  AND (r.key = ANY(%s) OR m.role = ANY(%s))
                """,
                [organization_id, type_, title, body, href, entity_type, entity_uid,
                 organization_id, list(roles), list(roles)])
            written = cur.rowcount
            if written == 0:
                # A Personal workspace has no role rows: its owner is the one
                # person to tell.
                cur.execute(
                    """
                    INSERT INTO notifications (organization_id, user_id, type, title, body, href,
                                               entity_type, entity_uid)
                    SELECT %s, o.owner_user_id, %s, %s, %s, %s, %s, %s
                    FROM organizations o WHERE o.id = %s AND o.owner_user_id IS NOT NULL
                    """,
                    [organization_id, type_, title, body, href, entity_type, entity_uid, organization_id])
                written = cur.rowcount
        if email:
            _queue_email(cur, organization_id, type_, title, body, href, user_ids, roles)
        return int(written or 0)
    except Exception as exc:                                # pragma: no cover - never break the action
        log.debug("security notification %s suppressed: %s", kind, exc)
        return 0


def _queue_email(cur, organization_id: int, type_: str, title: str, body: str, href: str,
                 user_ids: Iterable[int] | None, roles: tuple[str, ...]) -> None:
    """Queue the same notice as an email, through the existing outbox.

    The outbox delivers when SMTP is configured and holds the message when it
    is not, so a security notice is never silently lost.
    """
    base = get_settings().app_base_url.rstrip("/")
    text = f"{body}\n\n{base}{href}\n"
    if user_ids is not None:
        rows = [(int(u),) for u in user_ids if u]
        for (user_id,) in rows:
            cur.execute("SELECT email FROM app_users WHERE id = %s", [user_id])
            row = cur.fetchone()
            if row and row.get("email"):
                outbox.queue(cur, organization_id=organization_id, recipient=row["email"],
                             kind=f"{type_}_notice", subject=title, body=text)
        return
    cur.execute(
        """
        SELECT u.email FROM organization_members m
        JOIN app_users u ON u.id = m.user_id
        LEFT JOIN authz_roles r ON r.id = m.role_id
        WHERE m.organization_id = %s AND m.status = 'active' AND (r.key = ANY(%s) OR m.role = ANY(%s))
        """,
        [organization_id, list(roles), list(roles)])
    for row in cur.fetchall():
        if row.get("email"):
            outbox.queue(cur, organization_id=organization_id, recipient=row["email"],
                         kind=f"{type_}_notice", subject=title, body=text)
