from __future__ import annotations

from typing import Any

from Backend.db import execute, table_exists, as_jsonb


def audit_event(action: str, entity_type: str | None = None, entity_id: str | int | None = None, *, organization_id: int | None = None, user_id: int | None = None, metadata: dict[str, Any] | None = None) -> None:
    try:
        if not table_exists("audit_logs"):
            return
        execute(
            """
            INSERT INTO audit_logs(organization_id, user_id, action, entity_type, entity_id, metadata)
            VALUES (%s, %s, %s, %s, %s, %s)
            """,
            [organization_id, user_id, action, entity_type, str(entity_id) if entity_id is not None else None, as_jsonb(metadata or {})],
        )
    except Exception:
        # Audit must never break product flows during local testing.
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
