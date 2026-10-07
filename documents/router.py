from __future__ import annotations

import logging
from typing import Literal, Optional

from fastapi import APIRouter, File, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel

from Backend.authz.guard import AccessDenied
from Backend.config import get_settings
from Backend.orchestration.contracts import OrchestrationError
from Backend.security import filetype
from Backend.documents.service import (count_documents, document_file, get_document, get_document_chunks,
                                       list_documents, save_upload, update_document)

router = APIRouter(prefix="/documents", tags=["Documents"])
log = logging.getLogger("madhav.documents")

DocumentKind = Literal["documents", "evidence", "strategy"]


@router.post("/upload")
async def upload(request: Request, file: UploadFile = File(...), matter_uid: str | None = None,
                 feature: DocumentKind = "documents", classification: Optional[str] = None):
    s = get_settings()
    content_length = request.headers.get("content-length")
    if content_length:
        try:
            if int(content_length) > s.max_upload_mb * 1024 * 1024:
                raise HTTPException(status_code=413, detail=f"Upload exceeds {s.max_upload_mb} MB limit")
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid Content-Length header")
    try:
        return await save_upload(file, matter_uid, idempotency_key=request.headers.get("Idempotency-Key"),
                                 feature=feature, classification=classification)
    except (OrchestrationError, AccessDenied):
        # quota / capacity: a readable 429 or 503 with Retry-After; access: a
        # uniform 404 — a matter the caller cannot reach looks like no matter.
        raise
    except ValueError as exc:
        status = 413 if "limit" in str(exc) else 422
        raise HTTPException(status_code=status, detail=str(exc))
    except Exception as exc:
        from Backend.security.errors import report

        raise HTTPException(status_code=400, detail=report(log, exc, "document upload"))


@router.get("")
def list_(
    matter_uid: str | None = None,
    feature: DocumentKind | None = None,
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0),
    count_only: bool = Query(False, description="Return only the count, with no rows and no limit"),
):
    """
    Documents the caller may read, or — with `count_only` — an exact count plus
    a `by_type` breakdown, since "Court Orders" is a subset the caller picks out
    by type.
    """
    if count_only:
        return count_documents(matter_uid, feature)
    return {"results": list_documents(matter_uid, limit, offset, feature)}


@router.get("/{document_uid}")
def get(document_uid: str, include_text: bool = False):
    doc = get_document(document_uid, include_text)
    if not doc:
        raise HTTPException(status_code=404, detail="Not found.")
    return doc


class DocumentPatch(BaseModel):
    title: Optional[str] = None
    classification: Optional[str] = None
    feature: Optional[DocumentKind] = None


@router.patch("/{document_uid}")
def patch(document_uid: str, payload: DocumentPatch):
    try:
        doc = update_document(document_uid, classification=payload.classification, feature=payload.feature,
                              title=payload.title)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    if not doc:
        raise HTTPException(status_code=404, detail="Not found.")
    return doc


@router.get("/{document_uid}/file")
def file(document_uid: str, download: bool = False):
    """Serve the stored original: inline to read it (`view`), or as an
    attachment (`download`, a separate permission, always audited)."""
    spec = document_file(document_uid, download=download)
    if not spec:
        raise HTTPException(status_code=404, detail="Not found.")
    mime = spec.get("mime_type") or filetype.OCTET
    disposition = filetype.safe_disposition(mime, download=download)
    if disposition == "attachment" and not download:
        # Only a few types can be shown in place without running anything from
        # the file. Everything else leaves as a download, and a download is its
        # own permission: asking again as one is what checks and audits it.
        spec = document_file(document_uid, download=True)
        if not spec:
            raise HTTPException(status_code=404, detail="Not found.")
    if spec["path"] is None:
        raise HTTPException(status_code=404, detail="Stored file is no longer available")
    return FileResponse(
        spec["path"],
        media_type=filetype.served_type(mime, disposition=disposition),
        filename=spec.get("file_name") or spec["path"].name,
        content_disposition_type=disposition,
        headers=filetype.response_headers(mime, disposition=disposition),
    )


@router.get("/{document_uid}/chunks")
def chunks(document_uid: str, limit: int = Query(100, ge=1, le=500)):
    return {"document_uid": document_uid, "chunks": get_document_chunks(document_uid, limit)}
