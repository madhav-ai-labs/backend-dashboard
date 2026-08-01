from __future__ import annotations

from fastapi import APIRouter, Query
from Backend.admin.service import db_stats, embedding_status, full_health, healing_stats, search_status

router = APIRouter(prefix="/admin", tags=["Admin / Monitoring"])


@router.get("/health/full")
def health_full():
    return full_health()


@router.get("/db/stats")
def stats(exact: bool = Query(False, description="Use exact COUNT(*). Keep false for large production tables.")):
    return db_stats(exact=exact)


@router.get("/embeddings/status")
def embeddings():
    return embedding_status()


@router.get("/healing/stats")
def healing():
    return healing_stats()


@router.get("/search/status")
def search():
    return search_status()
