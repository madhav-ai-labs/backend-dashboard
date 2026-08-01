from __future__ import annotations

from typing import Any
from uuid import uuid4

from Backend.db import execute, table_exists, as_jsonb
from Backend.utils.text import normalize_query


def record_search_event(query: str, mode: str, *, event_type: str = "search", matched_case_uid: str | None = None, opened_case_uid: str | None = None, clicked_case_uid: str | None = None, result_rank: int | None = None, organization_id: int | None = None, user_id: int | None = None, metadata: dict[str, Any] | None = None) -> None:
    try:
        if not table_exists("search_learning_events"):
            return
        execute(
            """
            INSERT INTO search_learning_events(
                event_uid, query_text, normalized_query, mode,
                matched_case_uid, clicked_case_uid, opened_case_uid,
                result_rank, event_type, organization_id, user_id, metadata
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            """,
            [str(uuid4()), query, normalize_query(query), mode, matched_case_uid, clicked_case_uid, opened_case_uid, result_rank, event_type, organization_id, user_id, as_jsonb(metadata or {})],
        )
    except Exception:
        return
