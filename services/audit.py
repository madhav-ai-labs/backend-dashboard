from __future__ import annotations

from typing import Any

from Backend.db import execute, table_exists, as_jsonb

#: Legacy action names that have a §33 event type of their own. Anything else is
#: recorded as LEGACY with the original action in its metadata.
_EVENT_TYPES = {
    "document.uploaded": "DOCUMENT_UPLOADED",
    "document_uploaded": "DOCUMENT_UPLOADED",
    "document.deleted": "DOCUMENT_DELETED",
    "document_deleted": "DOCUMENT_DELETED",
    "artifact.created": "DRAFT_CREATED",
    "artifact_created": "DRAFT_CREATED",
    "draft.created": "DRAFT_CREATED",
    "case.viewed": "CASE_ACCESSED",
    "case_viewed": "CASE_ACCESSED",
    "member.added": "ORGANIZATION_MEMBER_ADDED",
    "member_added": "ORGANIZATION_MEMBER_ADDED",
    "role.changed": "PERMISSION_CHANGED",
    "member.role_changed": "PERMISSION_CHANGED",
    # Authentication and account security: the events an incident review starts from.
    "auth.login": "AUTH_LOGIN",
    "auth.login_failed": "AUTH_LOGIN_FAILED",
    "auth.logout": "AUTH_LOGOUT",
    "auth.register": "ACCOUNT_REGISTERED",
    "auth.register_existing": "REGISTRATION_FOR_EXISTING_ACCOUNT",
    "account.password_changed": "PASSWORD_CHANGED",
    "account.2fa_enabled": "MFA_ENABLED",
    "account.2fa_disabled": "MFA_DISABLED",
    "account.backup_codes": "BACKUP_CODES_REGENERATED",
    "account.session_revoked": "SESSION_REVOKED",
    "account.close": "ACCOUNT_CLOSED",
    "account.profile.update": "PROFILE_UPDATED",
    "workspace.create": "MATTER_CREATED",
    "policy.accepted": "POLICY_ACCEPTED",
}


def audit_event(action: str, entity_type: str | None = None, entity_id: str | int | None = None, *, organization_id: int | None = None, user_id: int | None = None, metadata: dict[str, Any] | None = None) -> None:
    """Record an audit event.

    Written twice on purpose: to `audit_logs`, which existing readers query, and
    to the append-only, hash-chained `audit_events` stream (orchestration §33),
    which is the one that can prove it was not edited.
    """
    try:
        if table_exists("audit_logs"):
            execute(
                """
                INSERT INTO audit_logs(organization_id, user_id, action, entity_type, entity_id, metadata)
                VALUES (%s, %s, %s, %s, %s, %s)
                """,
                [organization_id, user_id, action, entity_type, str(entity_id) if entity_id is not None else None, as_jsonb(metadata or {})],
            )
    except Exception:
        # Audit must never break product flows during local testing.
        pass
    try:
        from Backend.orchestration import audit

        event_type = _EVENT_TYPES.get((action or "").lower(), "LEGACY")
        audit.record(event_type, organization_id=organization_id, actor_id=user_id, resource_type=entity_type,
                     resource_id=entity_id, metadata={**(metadata or {}), "action": action})
    except Exception:
        return


def usage_event(event_type: str, *, organization_id: int | None = None, user_id: int | None = None, units: int = 1, metadata: dict[str, Any] | None = None) -> None:
    try:
        if not table_exists("usage_events"):
            return
        execute(
            """
            INSERT INTO usage_events(organization_id, user_id, event_type, units, metadata)
            VALUES (%s, %s, %s, %s, %s)
            """,
            [organization_id, user_id, event_type, units, as_jsonb(metadata or {})],
        )
    except Exception:
        return
