from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Body, File, HTTPException, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from Backend.account import service
from Backend.auth import credentials, events as auth_events, sessions
from Backend.auth.context import get_current_context
from Backend.auth.credentials import CredentialError
from Backend.security.models import StrictModel

router = APIRouter(prefix="/account", tags=["Account"])


class ProfilePatch(StrictModel):
    """Partial update -- every field optional, omitted fields untouched."""

    full_name: Optional[str] = None
    email: Optional[str] = None
    phone: Optional[str] = None
    designation: Optional[str] = None
    bar_id: Optional[str] = None
    firm: Optional[str] = None
    bio: Optional[str] = None
    # A value the frontend picks from its own palette; stored, never chosen here.
    monogram_color: Optional[str] = None


class PreferencesBody(StrictModel):
    # Opaque on purpose: AppPreferences is a UI shape, and validating it here
    # would mean a backend release for every new toggle.
    preferences: Dict[str, Any]


class PasswordChange(StrictModel):
    current_password: Optional[str] = None
    new_password: str


class CodeBody(StrictModel):
    code: str


class PasswordBody(StrictModel):
    password: str


class CloseAccount(StrictModel):
    # Asked for again, when the account has one: a session left open is not
    # enough to delete an account.
    password: Optional[str] = Field(default=None, max_length=1000)
    reason: Optional[str] = Field(default=None, max_length=500)


# -- Profile ----------------------------------------------------------------

@router.get("/profile")
def profile():
    try:
        return service.get_profile()
    except service.AccountError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@router.patch("/profile")
def patch_profile(payload: ProfilePatch):
    # `exclude_unset` matters: it distinguishes "clear the bio" (explicit null)
    # from "leave the bio alone" (field absent).
    try:
        return service.update_profile(payload.model_dump(exclude_unset=True))
    except service.AccountError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


# -- Avatar -----------------------------------------------------------------

@router.post("/avatar")
async def upload_avatar(file: UploadFile = File(...)):
    try:
        return await service.save_avatar(file)
    except service.AccountError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.delete("/avatar")
def remove_avatar():
    return service.delete_avatar()


@router.get("/avatar/{user_uid}")
def avatar(user_uid: str):
    """Serve the stored photo. Scoped to the caller's organization, so a uid
    from elsewhere resolves to nothing."""
    try:
        found = service.avatar_file(user_uid)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    return FileResponse(found["path"], media_type=found["mime"], filename=Path(found["path"]).name,
                        content_disposition_type="inline",
                        headers={"Cache-Control": "private, max-age=300", "X-Content-Type-Options": "nosniff",
                                 "Content-Security-Policy": "sandbox; default-src 'none'"})


# -- Preferences ------------------------------------------------------------

@router.get("/preferences")
def preferences():
    return service.get_preferences()


@router.put("/preferences")
def put_preferences(payload: PreferencesBody):
    return service.save_preferences(payload.preferences)


# -- Security ---------------------------------------------------------------

@router.get("/security")
def security():
    """What the Security screen renders. Carries no secret."""
    ctx = get_current_context()
    return credentials.security_summary(int(ctx["user_id"]))


@router.post("/password")
def change_password(payload: PasswordChange):
    ctx = get_current_context()
    user_id = int(ctx["user_id"])
    existing = credentials.get_credentials(user_id)

    # Only demanded when one is actually set, so the dev user (and any account
    # created before passwords existed) can set a first password.
    if existing and existing.get("password_hash"):
        if not credentials.verify_password(payload.current_password or "", existing["password_hash"]):
            raise HTTPException(status_code=400, detail="That current password is not right.")
    try:
        credentials.set_password(user_id, payload.new_password)
    except CredentialError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    # Changing a password ends every other session; the one making the change
    # keeps working, which is what a user expects.
    revoked = sessions.revoke_all(user_id, except_session_uid=ctx.get("session_uid"))
    auth_events.record("account.password_changed", user_id=user_id, organization_id=ctx.get("organization_id"),
                       metadata={"other_sessions_ended": revoked})
    return {"updated": True, "other_sessions_ended": revoked}


@router.post("/2fa/enrol")
def enrol_2fa():
    ctx = get_current_context()
    return credentials.begin_enrolment(int(ctx["user_id"]), str(ctx.get("user_email") or ""))


@router.post("/2fa/verify")
def verify_2fa(payload: CodeBody):
    ctx = get_current_context()
    try:
        codes = credentials.confirm_enrolment(int(ctx["user_id"]), payload.code)
    except CredentialError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    auth_events.record("account.2fa_enabled", user_id=int(ctx["user_id"]),
                       organization_id=ctx.get("organization_id"))
    # Shown exactly once. They are stored only as hashes.
    return {"enabled": True, "backup_codes": codes}


@router.post("/2fa/disable")
def disable_2fa(payload: PasswordBody):
    ctx = get_current_context()
    user_id = int(ctx["user_id"])
    existing = credentials.get_credentials(user_id)
    # Turning protection off is exactly when a password should be required.
    if existing and existing.get("password_hash"):
        if not credentials.verify_password(payload.password or "", existing["password_hash"]):
            raise HTTPException(status_code=400, detail="That password is not right.")
    credentials.disable_totp(user_id)
    auth_events.record("account.2fa_disabled", user_id=user_id, organization_id=ctx.get("organization_id"))
    return {"enabled": False}


@router.post("/2fa/backup-codes")
def new_backup_codes():
    ctx = get_current_context()
    user_id = int(ctx["user_id"])
    existing = credentials.get_credentials(user_id)
    if not existing or not existing.get("totp_enabled"):
        raise HTTPException(status_code=400, detail="Two-factor authentication is not enabled.")
    codes = credentials.regenerate_backup_codes(user_id)
    auth_events.record("account.backup_codes", user_id=user_id, organization_id=ctx.get("organization_id"))
    return {"backup_codes": codes}


# -- Sessions ---------------------------------------------------------------

@router.get("/sessions")
def list_sessions():
    ctx = get_current_context()
    rows: List[Dict[str, Any]] = sessions.list_sessions(int(ctx["user_id"]))
    current = ctx.get("session_uid")
    for row in rows:
        row["current"] = row.get("session_uid") == current
    return {"results": rows}


@router.delete("/sessions/{session_uid}")
def revoke_session(session_uid: str):
    ctx = get_current_context()
    if not sessions.revoke_session(session_uid, int(ctx["user_id"])):
        raise HTTPException(status_code=404, detail="Session not found")
    auth_events.record("account.session_revoked", user_id=int(ctx["user_id"]),
                       organization_id=ctx.get("organization_id"), metadata={"sessions": 1})
    return {"revoked": True, "session_uid": session_uid}


@router.delete("/sessions")
def revoke_other_sessions():
    ctx = get_current_context()
    revoked = sessions.revoke_all(int(ctx["user_id"]), except_session_uid=ctx.get("session_uid"))
    auth_events.record("account.session_revoked", user_id=int(ctx["user_id"]),
                       organization_id=ctx.get("organization_id"), metadata={"sessions": revoked})
    return {"revoked": revoked}


# -- Export and closure -----------------------------------------------------

@router.get("/export")
def export():
    return service.export_account()


@router.get("/deletion")
def deletion_preview():
    """What deleting the account would remove, what would stay, and anything in the way."""
    return service.deletion_preview()


@router.delete("/email-change")
def cancel_email_change():
    """Withdraw a new address that has not been confirmed yet. The account keeps the one it has."""
    from Backend.auth import email_verification

    return {"withdrawn": email_verification.cancel_change(int(get_current_context()["user_id"]))}


@router.delete("")
def close(payload: Optional[CloseAccount] = Body(default=None)):
    """Delete the account. Closed at once; removed, with the Personal workspace, after the grace period."""
    from Backend.account.deletion import AccountDeletionError

    body = payload or CloseAccount()
    try:
        return service.close_account(password=body.password, reason=body.reason or "")
    except AccountDeletionError as exc:
        raise HTTPException(status_code=exc.status, detail={"code": exc.code, "message": exc.message,
                                                            "blockers": exc.blockers})
