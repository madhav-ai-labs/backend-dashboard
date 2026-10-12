from __future__ import annotations

import logging
from typing import Literal, Optional

from fastapi import APIRouter, File, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from Backend.authz.guard import AccessDenied
from Backend.config import get_settings
from Backend.orchestration.contracts import OrchestrationError
from Backend.security import filetype
from Backend.documents import ocr, service
from Backend.documents.service import (DocumentError, DuplicateDocument, count_documents, document_file,
                                       get_document, get_document_chunks, list_page, save_upload, update_document)

router = APIRouter(prefix="/documents", tags=["Documents"])
log = logging.getLogger("madhav.documents")

DocumentKind = Literal["documents", "evidence", "strategy"]
#: Spelled out so the schema says which there are; `casespace_documents_check.py`
#: asserts this is `service.DOCUMENT_TYPES`.
DocumentType = Literal["fir", "charge_sheet", "affidavit", "contract", "petition", "court_order", "notice",
                       "document", "complaint", "police_report", "judgment", "bail_application",
                       "written_statement", "reply", "medical_report", "forensic_report", "witness_statement",
                       "evidence", "legal_notice", "correspondence", "annexure", "photo", "video", "audio", "other"]


def _too_large(request: Request) -> None:
    s = get_settings()
    content_length = request.headers.get("content-length")
    if content_length:
        try:
            if int(content_length) > s.max_upload_mb * 1024 * 1024:
                raise HTTPException(status_code=413, detail=f"Upload exceeds {s.max_upload_mb} MB limit")
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid Content-Length header")


def _duplicate(exc: DuplicateDocument) -> HTTPException:
    return HTTPException(status_code=409, detail={
        "code": "duplicate_document",
        "message": "This file is already in this matter.",
        "existing": exc.existing,
    })


def _refused(exc: DocumentError) -> HTTPException:
    return HTTPException(status_code=exc.status, detail={"code": exc.code, "message": exc.message})


@router.post("/upload")
async def upload(request: Request, file: UploadFile = File(...), matter_uid: str | None = None,
                 feature: DocumentKind = "documents", classification: Optional[str] = None,
                 duplicates: Literal["keep", "refuse"] = "keep"):
    """Store a document and start processing it.

    The answer comes back as soon as the file is stored: `processing.state` is
    `processing` until its text has been extracted. `duplicate_of` lists
    documents already in the same matter with exactly these bytes; with
    `duplicates=refuse` such a file is not stored and the answer is
    `409 duplicate_document` naming them.
    """
    _too_large(request)
    try:
        return await save_upload(file, matter_uid, idempotency_key=request.headers.get("Idempotency-Key"),
                                 feature=feature, classification=classification, duplicates=duplicates)
    except DuplicateDocument as exc:
        raise _duplicate(exc)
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
    document_type: DocumentType | None = None,
    q: str | None = Query(None, max_length=200, description="Matches the title and the file name"),
    archived: Literal["include", "exclude", "only"] = "include",
    sort: Literal["uploaded", "title", "type", "size"] = "uploaded",
    order: Literal["asc", "desc"] = "desc",
):
    """
    Documents the caller may read, or — with `count_only` — an exact count plus
    a `by_type` breakdown, since "Court Orders" is a subset the caller picks out
    by type.

    A page of rows, with `total` and `has_more`. Each row carries `processing`:
    what state the document is in, in words, and whether it has been read.
    """
    if count_only:
        return count_documents(matter_uid, feature)
    try:
        return list_page(matter_uid, limit, offset, feature, document_type=document_type, q=q, archived=archived,
                         sort=sort, order=order)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))


@router.get("/capabilities")
def capabilities():
    """What this deployment can do with a document: the types it can be given,
    the size it accepts, and whether scanned pages and meaning-based search are
    available here. A screen says what is true of this deployment, not of the
    product in general."""
    s = get_settings()
    return {
        "types": list(service.DOCUMENT_TYPES),
        "max_upload_mb": int(s.max_upload_mb),
        "max_pages": int(s.max_upload_pages),
        "ocr": ocr.status(),
        "semantic_search": bool(s.enable_embeddings),
        "reading": bool(s.enable_llm),
    }


@router.get("/{document_uid}")
def get(document_uid: str, include_text: bool = False):
    doc = get_document(document_uid, include_text)
    if not doc:
        raise HTTPException(status_code=404, detail="Not found.")
    return doc


class DocumentDetails(BaseModel):
    """What a lawyer knows about a document that the file does not say. An
    empty string clears one."""

    document_date: Optional[str] = Field(None, max_length=300)
    source: Optional[str] = Field(None, max_length=300)
    author: Optional[str] = Field(None, max_length=300)
    description: Optional[str] = Field(None, max_length=2000)
    tags: Optional[list[str]] = None


class DocumentPatch(BaseModel):
    title: Optional[str] = None
    classification: Optional[str] = None
    feature: Optional[DocumentKind] = None
    document_type: Optional[DocumentType] = None
    details: Optional[DocumentDetails] = None


@router.patch("/{document_uid}")
def patch(document_uid: str, payload: DocumentPatch):
    try:
        doc = update_document(
            document_uid, classification=payload.classification, feature=payload.feature, title=payload.title,
            document_type=payload.document_type,
            details=payload.details.model_dump(exclude_unset=True) if payload.details is not None else None)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    if not doc:
        raise HTTPException(status_code=404, detail="Not found.")
    return doc


@router.delete("/{document_uid}")
def delete(document_uid: str):
    """Delete a document.

    Hidden at once, restorable until `purge_after` (Settings → Data retention),
    then removed with everything derived from it: its text, its passages, the
    quoted words on values read from it. Refused under a legal hold (409).
    `GET .../dependents` says what rests on it before this is called.
    """
    scheduled = service.delete_document(document_uid)
    return {"deleted": True, "document_uid": document_uid, "scheduled": True,
            "purge_after": scheduled["purge_after"], "held": scheduled["held"],
            "request_uid": scheduled["request_uid"], "note": scheduled["note"]}


@router.get("/{document_uid}/dependents")
def dependents(document_uid: str):
    """What in the matter rests on this document, and a sentence saying what
    deleting it will do. For the confirmation shown before a delete."""
    return service.dependents(document_uid)


@router.post("/{document_uid}/archive")
def archive(document_uid: str):
    """Put a document aside without deleting it. It stays readable, and stays
    the source of what was read from it."""
    return service.set_archived(document_uid, True)


@router.post("/{document_uid}/restore")
def restore(document_uid: str):
    """Bring an archived document back among the working papers."""
    return service.set_archived(document_uid, False)


@router.post("/{document_uid}/replace")
async def replace(document_uid: str, request: Request, file: UploadFile = File(...)):
    """Upload a new version. The file is stored as a new document that says
    which one it supersedes; the old one is archived, not changed."""
    _too_large(request)
    try:
        return await service.replace_document(document_uid, file,
                                              idempotency_key=request.headers.get("Idempotency-Key"))
    except (OrchestrationError, AccessDenied):
        raise
    except ValueError as exc:
        status = 413 if "limit" in str(exc) else 422
        raise HTTPException(status_code=status, detail=str(exc))


@router.get("/{document_uid}/versions")
def versions(document_uid: str):
    """This document and the ones it replaced or was replaced by, oldest first."""
    return {"document_uid": document_uid, "versions": service.versions(document_uid)}


@router.post("/{document_uid}/reprocess", status_code=202)
def reprocess(document_uid: str):
    """Read the stored file again: after a failure, or once scanned pages can
    be read here. Nothing already recorded from it is removed."""
    try:
        return service.reprocess(document_uid)
    except DocumentError as exc:
        raise _refused(exc)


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
