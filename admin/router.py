"""Platform diagnostics.

`/admin/health/full` is the frontend's reachability probe and answers without a
session — but only with what the probe reads. The database's own error text
(host names, driver messages) is shown to Madhav.ai platform staff only.
Everything else here describes the whole platform (global corpus counts,
embeddings, search, healing) and is platform staff only (`platform.admin.view`).
"""
from __future__ import annotations

from fastapi import APIRouter, Query

from Backend.admin.service import db_stats, embedding_status, full_health, healing_stats, search_status
from Backend.auth.context import current_context_or_none

router = APIRouter(prefix="/admin", tags=["Admin / Monitoring"])


def _staff() -> None:
    from Backend.authz.guard import require_capability

    require_capability("platform.admin.view")


def _is_staff() -> bool:
    if current_context_or_none() is None:
        return False
    from Backend.authz.guard import allowed_capability

    try:
        return allowed_capability("platform.admin.view")
    except Exception:
        return False


@router.get("/health/full")
def health_full():
    body = full_health()
    if not _is_staff():
        body = {k: body.get(k) for k in ("service", "version", "db_ok", "llm_enabled", "embeddings_enabled",
                                        "auth_disabled")}
        body["db_error"] = None if body["db_ok"] else "The database is unavailable."
    return body


@router.get("/db/stats")
def stats(exact: bool = Query(False, description="Use exact COUNT(*). Keep false for large production tables.")):
    _staff()
    return db_stats(exact=exact)


@router.get("/embeddings/status")
def embeddings():
    _staff()
    return embedding_status()


@router.get("/healing/stats")
def healing():
    _staff()
    return healing_stats()


@router.get("/search/status")
def search():
    _staff()
    return search_status()
