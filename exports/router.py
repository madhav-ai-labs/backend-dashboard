"""Export endpoints.

    POST /exports                  build one (scope and format chosen by the caller)
    GET  /exports                  the ones this caller may see
    GET  /exports/{uid}            one export's state and counts
    GET  /exports/{uid}/download   the file, counted and audited

`GET /account/export` is unchanged and still answers synchronously for a
person's own data; these are the durable, scoped exports an organization needs.
"""
from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Query
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from Backend.authz import guard
from Backend.exports import service
from Backend.exports.service import ExportError
from Backend.security.models import StrictModel

router = APIRouter(prefix="/exports", tags=["Exports"])


class ExportRequest(StrictModel):
    scope: Literal["own", "context", "matters"] = "context"
    matter_uids: list[str] | None = Field(default=None, max_length=500)
    format: Literal["json", "zip"] = "json"
    reason: str = Field(default="", max_length=500)


@router.post("", status_code=201)
def create_export(payload: ExportRequest):
    return service.create(guard.principal(), scope=payload.scope, matter_uids=payload.matter_uids,
                          format=payload.format, reason=payload.reason)


@router.get("")
def list_exports(limit: int = Query(25, ge=1, le=100)):
    return {"results": service.listing(guard.principal(), limit=limit)}


@router.get("/{uid}")
def export_detail(uid: str):
    return service.detail(guard.principal(), uid)


@router.get("/{uid}/download")
def download_export(uid: str):
    path, filename, counted = service.download(guard.principal(), uid)
    return FileResponse(
        path, filename=filename,
        media_type="application/zip" if filename.endswith(".zip") else "application/json",
        headers={"Cache-Control": "no-store",
                 # So the caller can see how many downloads are left without
                 # another request.
                 "X-Download-Count": str(counted["downloads"]),
                 "X-Download-Limit": str(counted["max_downloads"])},
    )


def export_error_handler(_request, exc: ExportError):
    from fastapi.responses import JSONResponse

    return JSONResponse(status_code=exc.status, content={"detail": {"code": exc.code, "message": exc.message}})
