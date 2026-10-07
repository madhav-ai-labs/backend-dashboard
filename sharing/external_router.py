"""The external viewer's API.

Everything here runs with the request identity set to "anonymous" by the auth
middleware — no member session, no dev fallback. The only credential that
counts is the external session cookie, which the browser sends only to
/external paths.
"""
from __future__ import annotations

from fastapi import APIRouter, Request, Response
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from Backend.authz.principal import Principal, acting_as
from Backend.config import get_settings
from Backend.security import filetype
from Backend.sharing import external
from Backend.sharing.external import EXTERNAL_COOKIE, EXTERNAL_COOKIE_PATH, ExternalError
from Backend.security.models import StrictModel

router = APIRouter(prefix="/external", tags=["External viewer"])


def _principal(request: Request) -> Principal | None:
    return external.session_principal(request.cookies.get(EXTERNAL_COOKIE))


def _require(request: Request) -> Principal:
    p = _principal(request)
    if p is None:
        raise ExternalError(401, "verification_required", "Confirm your email to open this item.")
    return p


class TokenBody(StrictModel):
    token: str = Field(min_length=10, max_length=200)


class ConfirmBody(TokenBody):
    code: str = Field(min_length=6, max_length=6)


@router.post("/open")
def open_link(payload: TokenBody, request: Request):
    return external.open_link(payload.token, _principal(request))


@router.post("/verify/start")
def verify_start(payload: TokenBody):
    return external.start(payload.token)


@router.post("/verify/confirm")
def verify_confirm(payload: ConfirmBody, request: Request, response: Response):
    from Backend.auth.middleware import request_meta

    meta = request_meta(request)
    body, token = external.confirm(payload.token, payload.code, user_agent=meta["user_agent"],
                                   ip=meta["ip_address"])
    s = get_settings()
    response.set_cookie(EXTERNAL_COOKIE, token, httponly=True, secure=s.session_cookie_secure,
                        samesite="lax", max_age=int(external.SESSION_MAX.total_seconds()),
                        path=EXTERNAL_COOKIE_PATH)
    return body


@router.post("/logout", status_code=204)
def logout(request: Request):
    external.end_session(request.cookies.get(EXTERNAL_COOKIE))
    response = Response(status_code=204)
    response.delete_cookie(EXTERNAL_COOKIE, path=EXTERNAL_COOKIE_PATH)
    return response


@router.get("/shares/{share_uid}")
def view(share_uid: str, request: Request):
    p = _require(request)
    with acting_as(p):
        return external.view(p, share_uid)


@router.get("/shares/{share_uid}/file")
def file(share_uid: str, request: Request, download: bool = False):
    p = _require(request)
    with acting_as(p):
        spec = external.stored_file(p, share_uid, download=download)
    headers = filetype.response_headers(spec["media_type"], disposition=spec["disposition"])
    if "content" in spec:
        return Response(spec["content"], media_type=spec["media_type"], headers={
            **headers, "Content-Disposition": f'attachment; filename="{spec["filename"]}"'})
    return FileResponse(spec["path"],
                        media_type=filetype.served_type(spec["media_type"], disposition=spec["disposition"]),
                        filename=spec["filename"], content_disposition_type=spec["disposition"], headers=headers)


@router.get("/shares/{share_uid}/comments")
def comments(share_uid: str, request: Request):
    p = _require(request)
    with acting_as(p):
        return {"results": external.comments(p, share_uid)}


class CommentBody(StrictModel):
    body: str = Field(min_length=1, max_length=5000)


@router.post("/shares/{share_uid}/comments", status_code=201)
def comment(share_uid: str, payload: CommentBody, request: Request):
    p = _require(request)
    with acting_as(p):
        return external.add_comment(p, share_uid, payload.body)
