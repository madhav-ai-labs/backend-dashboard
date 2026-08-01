from __future__ import annotations

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import FileResponse
from pathlib import Path

from Backend.cases.service import get_case_authority, get_case_citations, get_case_paragraphs, get_case_relationships, get_case_viewer
from Backend.services.resolved_case_service import get_case_by_uid, list_cases

router = APIRouter(prefix="/cases", tags=["Cases"])


@router.get("")
def cases(limit: int = Query(20, ge=1, le=100), offset: int = Query(0, ge=0)):
    return {"results": list_cases(limit, offset), "limit": limit, "offset": offset}


@router.get("/{case_uid}")
def case_detail(case_uid: str):
    case = get_case_by_uid(case_uid)
    if not case:
        raise HTTPException(status_code=404, detail="Case not found")
    return case


@router.get("/{case_uid}/viewer")
def case_viewer(case_uid: str, query: str | None = None):
    payload = get_case_viewer(case_uid, query=query)
    if not payload:
        raise HTTPException(status_code=404, detail="Case not found")
    return payload


@router.get("/{case_uid}/paragraphs")
def paragraphs(case_uid: str, limit: int = Query(100, ge=1, le=500), offset: int = Query(0, ge=0)):
    return {"paragraphs": get_case_paragraphs(case_uid, limit, offset)}


@router.get("/{case_uid}/citations")
def citations(case_uid: str, limit: int = Query(50, ge=1, le=200)):
    return {"citations": get_case_citations(case_uid, limit)}


@router.get("/{case_uid}/relationships")
def relationships(case_uid: str, limit: int = Query(50, ge=1, le=200)):
    return {"relationships": get_case_relationships(case_uid, limit)}


@router.get("/{case_uid}/authority")
def authority(case_uid: str):
    return {"authority": get_case_authority(case_uid)}


@router.get("/{case_uid}/pdf")
def pdf(case_uid: str):
    case = get_case_by_uid(case_uid)
    if not case:
        raise HTTPException(status_code=404, detail="Case not found")
    local_path = case.get("local_pdf_path")
    if local_path and Path(local_path).exists():
        return FileResponse(local_path, media_type="application/pdf", filename=Path(local_path).name)
    if case.get("pdf_url"):
        return {"pdf_url": case.get("pdf_url"), "message": "PDF is available as external URL."}
    raise HTTPException(status_code=404, detail="PDF not available for this case")
