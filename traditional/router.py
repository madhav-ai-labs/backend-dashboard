from __future__ import annotations

from fastapi import APIRouter, Query
from Backend.traditional.service import acts, courts, sections, years

router = APIRouter(prefix="/traditional", tags=["Traditional Mode"])


@router.get("/courts")
def get_courts(limit: int = Query(100, ge=1, le=500)):
    return {"results": courts(limit)}


@router.get("/years")
def get_years(limit: int = Query(200, ge=1, le=300)):
    return {"results": years(limit)}


@router.get("/acts")
def get_acts(limit: int = Query(200, ge=1, le=500)):
    return {"results": acts(limit)}


@router.get("/sections")
def get_sections(limit: int = Query(200, ge=1, le=500)):
    return {"results": sections(limit)}
