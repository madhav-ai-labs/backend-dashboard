from __future__ import annotations

from typing import Any
from uuid import uuid4

from Backend.db import execute, fetch_all, rows_to_jsonable, table_exists, as_jsonb
from Backend.utils.text import normalize_query


#: An alias or query mapping is only usable once a human has reviewed it.
#: Unreviewed rows are text one customer's searches taught the system; the
#: corpus is shared, so surfacing them would show one firm's phrasing of a
#: case to every other firm.
REVIEWED = ("approved", "auto_approved")

#: The platform setting that lets a customer's query teach the shared corpus.
#: Off unless set. The table it writes is global: a row there is one firm's
#: wording of what it was looking for, kept where every other firm's searches
#: are resolved. Review before use (above) limits who *sees* it; this decides
#: whether it is *collected* at all, which is the question a customer asks.
LEARNING_SETTING = "search.learn_from_queries"


def learning_enabled() -> bool:
    from Backend.authz import settings as platform_settings

    try:
        return platform_settings.get_bool(LEARNING_SETTING, False)
    except Exception:
        return False        # if the setting cannot be read, nothing is collected


def find_alias_matches(query: str, limit: int = 10) -> list[dict[str, Any]]:
    normalized = normalize_query(query)
    if not normalized:
        return []
    rows = fetch_all(
        """
        SELECT DISTINCT
            v.case_id,
            v.case_uid,
            v.resolved_case_title AS case_title,
            v.resolved_court_name AS court_name,
            v.resolved_judgment_year AS judgment_year,
            v.resolved_primary_citation AS primary_citation,
            v.resolved_petitioner AS petitioner,
            v.resolved_respondent AS respondent,
            GREATEST(COALESCE(v.alias_confidence,0), COALESCE(v.query_mapping_confidence,0), 0.88)::float AS score,
            CASE
              WHEN v.normalized_query = fn_normalize_case_query(%s) THEN 'query_mapping'
              WHEN v.normalized_alias = fn_normalize_case_query(%s) THEN 'case_alias'
              ELSE 'resolved_title_alias'
            END AS match_type,
            NULL::text AS snippet
        FROM v_case_search_aliases v
        WHERE (
                 (v.normalized_query = fn_normalize_case_query(%s) AND v.query_mapping_status = ANY(%s))
              OR (v.normalized_alias = fn_normalize_case_query(%s) AND v.alias_status = ANY(%s))
              -- The resolved title is the judgment's own metadata, not learned text.
              OR v.normalized_resolved_title = fn_normalize_case_query(%s)
        )
        ORDER BY score DESC
        LIMIT %s
        """,
        [query, query, query, list(REVIEWED), query, list(REVIEWED), query, limit],
    )
    return rows_to_jsonable(rows)


def learn_opened_case(query: str, case_id: int | None, case_uid: str | None, *, source_count_increment: int = 1) -> None:
    if not query or not case_uid or not learning_enabled() or not table_exists("query_case_mappings"):
        return
    normalized = normalize_query(query)
    if not normalized:
        return
    try:
        execute(
            """
            INSERT INTO query_case_mappings(mapping_uid, normalized_query, raw_query_example, case_id, case_uid, mapping_type, confidence, source_count, status, evidence)
            -- 'candidate' (the column's own default), never 'active': this is
            -- one customer's raw query text, and the corpus it maps into is
            -- shared by every tenant. It becomes usable when a reviewer
            -- approves it, exactly like a case alias.
            VALUES (%s, %s, %s, %s, %s, 'user_open_signal', 0.70, %s, 'candidate', %s)
            ON CONFLICT(normalized_query, case_uid) DO UPDATE SET
                source_count = query_case_mappings.source_count + EXCLUDED.source_count,
                confidence = LEAST(0.98, GREATEST(query_case_mappings.confidence, query_case_mappings.confidence + 0.03)),
                last_seen_at = NOW(),
                updated_at = NOW()
            """,
            [str(uuid4()), normalized, query, case_id, case_uid, source_count_increment, as_jsonb({"source": "case_open"})],
        )
    except Exception:
        return


def create_alias_candidate(case_id: int, case_uid: str, alias_text: str, alias_type: str = "search_variant", confidence: float = 0.76, source: str = "backend") -> None:
    if not table_exists("case_aliases") or not alias_text:
        return
    try:
        execute(
            """
            INSERT INTO case_aliases(alias_uid, case_id, case_uid, alias_text, normalized_alias, alias_type, source, confidence, source_count, status, evidence)
            VALUES (%s, %s, %s, %s, fn_normalize_case_query(%s), %s, %s, %s, 1, %s, %s)
            ON CONFLICT(case_uid, normalized_alias, alias_type) DO UPDATE SET
                source_count = case_aliases.source_count + 1,
                confidence = LEAST(0.98, GREATEST(case_aliases.confidence, EXCLUDED.confidence)),
                last_seen_at = NOW(),
                updated_at = NOW()
            """,
            [str(uuid4()), case_id, case_uid, alias_text, alias_text, alias_type, source, confidence, "pending", as_jsonb({"created_by": source})],
        )
    except Exception:
        return
