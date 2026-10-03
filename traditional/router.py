"""Corpus facet lists for the Traditional Mode filters.

Public-corpus aggregates — no tenant row is read here, so there is nothing to
scope. They still answer to `require_active_principal`: these are database
aggregates over 42k judgments, and an inactive account, a suspended seat or a
lapsed membership has no claim on them.
"""
from __future__ import annotations

from fastapi import APIRouter, Query

from Backend.authz import guard
from Backend.traditional.service import acts, courts, sections, years

router = APIRouter(prefix="/traditional", tags=["Traditional Mode"])


@router.get("/courts")
def get_courts(limit: int = Query(100, ge=1, le=500)):
    guard.require_active_principal()
    return {"results": courts(limit)}


@router.get("/years")
def get_years(limit: int = Query(200, ge=1, le=300)):
    guard.require_active_principal()
    return {"results": years(limit)}


@router.get("/acts")
def get_acts(limit: int = Query(200, ge=1, le=500)):
    guard.require_active_principal()
    return {"results": acts(limit)}


@router.get("/sections")
def get_sections(limit: int = Query(200, ge=1, le=500)):
    guard.require_active_principal()
    return {"results": sections(limit)}
