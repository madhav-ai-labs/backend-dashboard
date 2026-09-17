from __future__ import annotations

from typing import Any

from Backend.db import as_jsonb, execute, fetch_all, rows_to_jsonable
from Backend.auth.context import get_current_context


def _client_id(payload: dict[str, Any]) -> str | None:
    """
    The mark's own id, which the two engines put in different places.

    A PDF mark nests it under `mark.id` (the mark carries page + rects); a text
    mark holds it flat. Lifting it into its own column is what lets DELETE target
    a single mark without digging through JSON.
    """
    if payload.get("engine") == "pdf":
        mark = payload.get("mark")
        if isinstance(mark, dict):
            value = mark.get("id")
            return str(value) if value is not None else None
        return None
    value = payload.get("id")
    return str(value) if value is not None else None


def list_annotations(case_uid: str) -> list[dict[str, Any]]:
    """The caller's own marks on a case, both engines, oldest first.

    A highlight is its author's working note: nobody else in the context sees it.
    """
    ctx = get_current_context()
    rows = fetch_all(
        """
        SELECT payload
        FROM case_annotations
        WHERE organization_id = %s AND user_id = %s AND case_uid = %s
        ORDER BY created_at ASC
        """,
        [ctx["organization_id"], ctx["user_id"], case_uid],
    )
    # The stored payload IS the frontend's `StoredAnnotation`, so hand it back
    # unchanged rather than reassembling it.
    return [r["payload"] for r in rows_to_jsonable(rows)]


def save_annotation(case_uid: str, payload: dict[str, Any]) -> dict[str, Any]:
    """
    Persist one mark. Re-saving the same client id updates it in place, so a
    retry or a double-submit cannot produce a duplicate highlight.
    """
    ctx = get_current_context()
    engine = payload.get("engine")
    if engine not in ("pdf", "text"):
        raise ValueError("engine must be 'pdf' or 'text'")
    client_id = _client_id(payload)
    if not client_id:
        raise ValueError("annotation payload is missing its id")

    execute(
        """
        INSERT INTO case_annotations(organization_id, user_id, case_uid, engine, client_id, payload)
        VALUES (%s, %s, %s, %s, %s, %s)
        ON CONFLICT (organization_id, case_uid, client_id)
        DO UPDATE SET payload = EXCLUDED.payload, engine = EXCLUDED.engine, updated_at = NOW()
        -- Never another member's mark, even on an id collision.
        WHERE case_annotations.user_id = EXCLUDED.user_id
        """,
        [ctx["organization_id"], ctx["user_id"], case_uid, engine, client_id, as_jsonb(payload)],
    )
    return payload


def delete_annotation(case_uid: str, annotation_id: str) -> bool:
    ctx = get_current_context()
    rows = execute(
        """
        DELETE FROM case_annotations
        WHERE organization_id = %s AND user_id = %s AND case_uid = %s AND client_id = %s
        RETURNING id
        """,
        [ctx["organization_id"], ctx["user_id"], case_uid, annotation_id],
        returning=True,
    )
    return bool(rows)
