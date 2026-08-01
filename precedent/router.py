from __future__ import annotations

from fastapi import APIRouter, Query
from Backend.precedent.service import citation_chain, get_precedent_profile
from Backend.precedent.treatment_analyzer import analyze_treatment

router = APIRouter(prefix="/precedent", tags=["Precedent Intelligence"])


@router.get("/{case_uid}")
def profile(case_uid: str, depth: int = Query(1, ge=1, le=2), limit: int = Query(100, ge=1, le=200)):
    return get_precedent_profile(case_uid, depth, limit)


@router.get("/{case_uid}/chain")
def chain(case_uid: str, limit: int = Query(100, ge=1, le=300)):
    return citation_chain(case_uid, limit)


@router.get("/{case_uid}/treatment")
def treatment(case_uid: str, limit: int = Query(100, ge=1, le=300)):
    return analyze_treatment(case_uid, limit=limit)
