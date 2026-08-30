from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, File, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse

from Backend.config import get_settings
from Backend.documents.service import get_document, get_document_chunks, list_documents, save_upload

router = APIRouter(prefix="/documents", tags=["Documents"])


@router.post("/upload")
async def upload(request: Request, file: UploadFile = File(...), matter_uid: str | None = None):
    s = get_settings()
    content_length = request.headers.get("content-length")
    if content_length:
        try:
            if int(content_length) > s.max_upload_mb * 1024 * 1024:
                raise HTTPException(status_code=413, detail=f"Upload exceeds {s.max_upload_mb} MB limit")
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid Content-Length header")
    try:
        return await save_upload(file, matter_uid)
    except ValueError as exc:
        raise HTTPException(status_code=413, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.get("")
def list_(matter_uid: str | None = None, limit: int = Query(50, ge=1, le=100), offset: int = Query(0, ge=0)):
    return {"results": list_documents(matter_uid, limit, offset)}


@router.get("/{document_uid}")
def get(document_uid: str, include_text: bool = False):
    doc = get_document(document_uid, include_text)
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found")
    return doc


@router.get("/{document_uid}/file")
def file(document_uid: str):
    """Serve the stored original so an uploaded document can actually be read."""
    doc = get_document(document_uid)
    if not doc:
        raise HTTPException(status_code=404, detail="Document not found")
    path = doc.get("storage_path")
    if not path or not Path(path).exists():
        raise HTTPException(status_code=404, detail="Stored file is no longer available")
    return FileResponse(
        path,
        media_type=doc.get("mime_type") or "application/octet-stream",
        filename=doc.get("file_name") or Path(path).name,
    )


@router.get("/{document_uid}/chunks")
def chunks(document_uid: str, limit: int = Query(100, ge=1, le=500)):
    return {"document_uid": document_uid, "chunks": get_document_chunks(document_uid, limit)}
