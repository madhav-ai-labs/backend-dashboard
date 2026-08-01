from __future__ import annotations

from typing import Any

from Backend.config import get_settings
from Backend.db import fetch_all, fetch_one, rows_to_jsonable, table_exists, view_exists

MAIN_TABLES = [
    "legal_cases", "legal_paragraphs", "legal_semantic_chunks", "legal_citations",
    "case_relationships", "case_authority_scores", "workspace_matters",
    "workspace_documents", "workspace_sessions", "workspace_artifacts",
    "llm_case_enrichments", "metadata_correction_candidates", "case_aliases",
    "query_case_mappings", "search_learning_events",
]


def full_health() -> dict[str, Any]:
    s = get_settings()
    db_ok = False
    db_error = None
    try:
        row = fetch_one("SELECT 1 AS ok")
        db_ok = bool(row and row.get("ok") == 1)
    except Exception as exc:
        db_error = str(exc)
    return {
        "service": s.app_name,
        "version": s.app_version,
        "environment": s.environment,
        "auth_disabled": s.auth_disabled,
        "db_ok": db_ok,
        "db_error": db_error,
        "memory_bridge_enabled": s.memory_bridge_enabled,
        "llm_enabled": s.enable_llm,
        "embeddings_enabled": s.enable_embeddings,
        "cors_allow_credentials": s.cors_allow_credentials,
    }


def _approx_table_counts() -> dict[str, int | None]:
    rows = fetch_all(
        """
        SELECT relname AS table_name, GREATEST(n_live_tup, 0)::bigint AS approx_count
        FROM pg_stat_user_tables
        WHERE relname = ANY(%s)
        """,
        [MAIN_TABLES],
    )
    return {r["table_name"]: r.get("approx_count") for r in rows}


def db_stats(*, exact: bool = False) -> dict[str, Any]:
    """Return DB table health.

    Default mode uses pg_stat_user_tables estimates so this endpoint remains safe
    on million-row paragraph/chunk tables. Pass exact=true only during small local
    testing when COUNT(*) cost is acceptable.
    """
    approx_counts = {} if exact else _approx_table_counts()
    stats = []
    for table in MAIN_TABLES:
        exists = table_exists(table)
        count = None
        error = None
        count_mode = "exact" if exact else "approx"
        if exists:
            try:
                if exact:
                    row = fetch_one(f"SELECT COUNT(*) AS count FROM {table}")
                    count = row.get("count") if row else None
                else:
                    count = approx_counts.get(table)
            except Exception as exc:
                error = str(exc)
        stats.append({"table": table, "exists": exists, "count": count, "count_mode": count_mode, "error": error})
    return {"tables": stats}


def embedding_status() -> dict[str, Any]:
    if not table_exists("legal_semantic_chunks"):
        return {"available": False, "reason": "legal_semantic_chunks missing"}
    row = fetch_one(
        """
        SELECT COUNT(*) AS total_chunks,
               COUNT(*) FILTER (WHERE embedding IS NOT NULL) AS embedded_chunks,
               COUNT(*) FILTER (WHERE embedding IS NULL) AS pending_chunks,
               COUNT(DISTINCT embedding_model) FILTER (WHERE embedding_model IS NOT NULL) AS models
        FROM legal_semantic_chunks
        """
    )
    return row or {}


def healing_stats() -> dict[str, Any]:
    if view_exists("v_healing_layer_stats"):
        row = fetch_one("SELECT * FROM v_healing_layer_stats")
        return row or {}
    return {"available": False, "reason": "v_healing_layer_stats view missing"}


def search_status() -> dict[str, Any]:
    return {
        "extensions_expected": ["pg_trgm", "unaccent", "vector"],
        "views": {
            "case_search_document": view_exists("case_search_document"),
            "v_resolved_cases": view_exists("v_resolved_cases"),
            "v_case_search_aliases": view_exists("v_case_search_aliases"),
        },
        "tables": {
            "legal_cases": table_exists("legal_cases"),
            "legal_paragraphs": table_exists("legal_paragraphs"),
            "legal_semantic_chunks": table_exists("legal_semantic_chunks"),
            "case_aliases": table_exists("case_aliases"),
            "query_case_mappings": table_exists("query_case_mappings"),
        },
    }
