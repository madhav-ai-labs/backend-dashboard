"""Account-security events: audited as themselves, and told to the account's owner.

Signing in was the only authentication event in the audit stream, and it was
recorded as `LEGACY`. A failed sign-in, a changed password and two-factor being
switched off left no typed trace at all — which are exactly the events an
incident review starts from.

`record` writes one typed event (`services/audit.py` maps the action to its
event type) and, where the event is a change to how the account is protected,
tells the account's owner. Both are best-effort: an account action must not
fail because its record could not be written.

Nothing here stores what was typed. A failed sign-in for an address that has no
account is recorded as that — a failure for an unknown account — and not with
the address, which is as likely to be someone's typo as an attack.
"""
from __future__ import annotations

import logging
from typing import Any

from Backend.services.audit import audit_event

log = logging.getLogger("madhav.auth")

#: Changes the owner is told about, and the notice kind for each.
_NOTICES = {
    "account.password_changed": "password_changed",
    "account.2fa_enabled": "two_factor_enabled",
    "account.2fa_disabled": "two_factor_disabled",
}


def record(action: str, *, user_id: int | None, organization_id: int | None = None,
           metadata: dict[str, Any] | None = None) -> None:
    audit_event(action, "app_user", user_id, organization_id=organization_id, user_id=user_id,
                metadata=metadata or {})
    kind = _NOTICES.get(action)
    if kind is None or user_id is None or organization_id is None:
        return
    try:
        from Backend.db import db_cursor
        from Backend.notifications.security import notify_security

        with db_cursor(commit=True) as cur:
            notify_security(cur, kind, organization_id=organization_id, user_ids=[user_id],
                            link="/settings/security")
    except Exception as exc:        # a notice must never fail the action it describes
        log.debug("security notice %s suppressed: %s", kind, type(exc).__name__)
