"""Register, sign in, sign out, and report who is signed in.

These are the only routes reachable without a session when authentication is
on -- see EXEMPT_PREFIXES in `auth.middleware`.

The session token is delivered as an httpOnly cookie rather than in the
response body. A token the page can read is a token an XSS can steal, and
nothing in the frontend needs to see it.
"""
from __future__ import annotations

import re

from typing import Any, Dict, Optional

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, Field, field_validator

from Backend.auth import challenge, credentials, sessions
from Backend.auth.context import current_context_or_none
from Backend.auth.credentials import CredentialError
from Backend.auth.middleware import request_meta
from Backend.authz.principal import CONTEXT_COOKIE, ensure_personal_context
from Backend.config import get_settings
from Backend.db import as_jsonb, execute, fetch_one
from Backend.auth import events as auth_events
from Backend.policies import service as policies
from Backend.security.request_context import get_request_id
from Backend.services.audit import audit_event
from Backend.security.models import StrictModel

router = APIRouter(prefix="/auth", tags=["Authentication"])

# Deliberately identical for "no such account" and "wrong password". Telling
# the two apart turns the login form into a way to enumerate who has an account.
BAD_CREDENTIALS = "That email and password combination is not right."


# Shape only. Pydantic's EmailStr would pull in email-validator for a check
# that still cannot tell a real mailbox from a typo -- only sending to it can,
# and nothing here sends mail yet. The UNIQUE index on app_users.email is what
# actually keeps the column honest.
def _looks_like_email(value: str) -> str:
    # Lowercased: an address is one identity however it was typed, and two
    # accounts differing only in case would each be found by the other's sign-in.
    cleaned = (value or "").strip().lower()
    if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", cleaned):
        raise ValueError("Enter a valid email address.")
    return cleaned



class PolicyAcceptance(StrictModel):
    key: str = Field(max_length=40)
    version: str = Field(max_length=40)


class RegisterRequest(StrictModel):
    email: str
    password: str
    full_name: str = Field(min_length=1)
    # The notices the form showed and the person ticked. Required only when a
    # notice that needs acceptance has been published (`policies/service.py`).
    accepted_policies: list[PolicyAcceptance] = Field(default_factory=list, max_length=20)

    _check_email = field_validator("email")(_looks_like_email)


class LoginRequest(StrictModel):
    email: str
    password: str

    _check_email = field_validator("email")(_looks_like_email)


class SecondFactorRequest(StrictModel):
    challenge: str
    code: str
    # A backup code is accepted in the same field the authenticator code uses,
    # because from the user's side it is the same question.
    is_backup_code: bool = False



def _set_session_cookie(response: Response, token: str) -> None:
    s = get_settings()
    response.set_cookie(
        sessions.SESSION_COOKIE,
        token,
        httponly=True,
        secure=s.session_cookie_secure,
        samesite=s.session_cookie_samesite,
        max_age=s.session_ttl_days * 24 * 3600,
        path="/",
    )


def _find_user(email: str) -> Optional[Dict[str, Any]]:
    """The account, landing in its owner's Personal context.

    A session starts in the user's own workspace; moving into an organization
    is an explicit, validated switch (`POST /contexts/switch`). Picking "the
    first membership" instead would drop a user into whichever firm happened
    to be joined first.
    """
    user = fetch_one(
        """
        SELECT u.id, u.user_uid::text AS user_uid, u.email, u.full_name, u.status
        FROM app_users u
        WHERE lower(u.email) = lower(%s)
        """,
        [email],
    )
    if user and user.get("status") != "deleted":
        user["organization_id"] = ensure_personal_context(int(user["id"]), display_name=user.get("full_name"))
    return user


def _issue_session(request: Request, response: Response, user: Dict[str, Any]) -> Dict[str, Any]:
    meta = request_meta(request)
    token, _row = sessions.create_session(
        int(user["id"]),
        int(user["organization_id"]),
        user_agent=meta["user_agent"],
        ip_address=meta["ip_address"],
        ttl_days=get_settings().session_ttl_days,
    )
    _set_session_cookie(response, token)
    credentials.record_success(int(user["id"]))
    audit_event(
        "auth.login",
        "app_user",
        user["id"],
        organization_id=int(user["organization_id"]),
        user_id=int(user["id"]),
    )
    _notify_sign_in(int(user["id"]), int(user["organization_id"]))
    return {
        "authenticated": True,
        "user_uid": user["user_uid"],
        "email": user["email"],
        "full_name": user.get("full_name"),
    }


def _notify_sign_in(user_id: int, organization_id: int) -> None:
    """Tell the person they signed in — the one notice that is about them
    rather than about a workspace.

    Best-effort, and deliberately not a blocker: a notification failing must
    never stop somebody logging in.
    """
    from Backend.db import db_cursor
    from Backend.notifications.security import notify_security

    try:
        with db_cursor(commit=True) as cur:
            notify_security(cur, "new_login", organization_id=organization_id, user_ids=[user_id],
                            email=False)
    except Exception:                                      # pragma: no cover
        return


@router.post("/register")
def register(payload: RegisterRequest, request: Request, response: Response):
    s = get_settings()
    if not s.allow_registration:
        raise HTTPException(status_code=403, detail="Registration is closed on this deployment.")

    existing = _find_user(payload.email)
    if existing:
        raise HTTPException(status_code=409, detail="An account with that email already exists.")
    try:
        credentials.validate_password(payload.password)
    except CredentialError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    # Before the account exists: an account without its acceptances on record
    # is the state this is here to prevent. Raises, naming what is missing.
    required = policies.check_registration([a.model_dump() for a in payload.accepted_policies])

    # A new account gets its own Personal context and nothing else. Joining an
    # organization happens only by accepting that organization's invitation.
    rows = execute(
        """
        INSERT INTO app_users(email, full_name, auth_provider, auth_provider_uid, status, metadata)
        VALUES (%s, %s, 'password', %s, 'active', %s)
        RETURNING id, user_uid::text AS user_uid, email, full_name
        """,
        [payload.email, payload.full_name, payload.email, as_jsonb({"source": "self_registration"})],
        returning=True,
    )
    user = rows[0]
    user["organization_id"] = ensure_personal_context(int(user["id"]), display_name=payload.full_name)
    credentials.set_password(int(user["id"]), payload.password)
    for policy in required:
        policies.accept(int(user["id"]), policy["key"], policy["version"],
                        organization_id=int(user["organization_id"]), request_ref=get_request_id())
    auth_events.record("auth.register", user_id=int(user["id"]), organization_id=int(user["organization_id"]))
    return _issue_session(request, response, user)


@router.post("/login")
def login(payload: LoginRequest, request: Request, response: Response):
    user = _find_user(payload.email)
    if not user or user.get("status") == "deleted" or not user.get("organization_id"):
        # Recorded without the address typed: a failure for no known account.
        auth_events.record("auth.login_failed", user_id=None, metadata={"known_account": False})
        raise HTTPException(status_code=401, detail=BAD_CREDENTIALS)

    row = credentials.get_credentials(int(user["id"]))
    if credentials.is_locked(row):
        auth_events.record("auth.login_failed", user_id=int(user["id"]),
                           organization_id=int(user["organization_id"]), metadata={"locked": True})
        raise HTTPException(
            status_code=429,
            detail="Too many attempts. Try again in a few minutes.",
        )
    if not row or not credentials.verify_password(payload.password, row.get("password_hash")):
        credentials.record_failure(int(user["id"]))
        auth_events.record("auth.login_failed", user_id=int(user["id"]),
                           organization_id=int(user["organization_id"]), metadata={"stage": "password"})
        raise HTTPException(status_code=401, detail=BAD_CREDENTIALS)

    if row.get("totp_enabled"):
        # A correct password is not yet a session.
        return {
            "authenticated": False,
            "two_factor_required": True,
            "challenge": challenge.issue(int(user["id"]), int(user["organization_id"])),
        }

    return _issue_session(request, response, user)


@router.post("/login/2fa")
def login_second_factor(payload: SecondFactorRequest, request: Request, response: Response):
    claim = challenge.verify(payload.challenge)
    if not claim:
        raise HTTPException(status_code=400, detail="That sign-in attempt expired. Please start again.")

    user_id = claim["user_id"]
    row = credentials.get_credentials(user_id)
    if credentials.is_locked(row):
        raise HTTPException(status_code=429, detail="Too many attempts. Try again in a few minutes.")

    ok = (
        credentials.consume_backup_code(user_id, payload.code)
        if payload.is_backup_code
        else credentials.verify_totp((row or {}).get("totp_secret"), payload.code)
    )
    if not ok:
        credentials.record_failure(user_id)
        auth_events.record("auth.login_failed", user_id=int(user_id),
                           organization_id=int(claim["organization_id"]), metadata={"stage": "second_factor"})
        raise HTTPException(status_code=401, detail="That code is not right.")

    user = fetch_one(
        "SELECT id, user_uid::text AS user_uid, email, full_name FROM app_users WHERE id = %s",
        [user_id],
    )
    if not user:
        raise HTTPException(status_code=401, detail=BAD_CREDENTIALS)
    user["organization_id"] = claim["organization_id"]
    return _issue_session(request, response, user)


@router.post("/logout")
def logout(response: Response):
    ctx = current_context_or_none()
    if ctx and ctx.get("session_uid"):
        sessions.revoke_session(str(ctx["session_uid"]), int(ctx["user_id"]))
        auth_events.record("auth.logout", user_id=int(ctx["user_id"]),
                           organization_id=ctx.get("organization_id"))
    # Cleared regardless, so a stale or already-revoked cookie still goes away.
    response.delete_cookie(sessions.SESSION_COOKIE, path="/")
    response.delete_cookie(CONTEXT_COOKIE, path="/")
    return {"signed_out": True}


@router.get("/session")
def session():
    """Who is signed in, if anyone.

    Exempt from the auth guard on purpose: this is how the frontend asks
    whether it needs to show the sign-in screen, so it must be answerable
    without a session. `auth_disabled` tells the client that sign-in is not
    being enforced on this deployment.
    """
    ctx = current_context_or_none()
    if not ctx:
        return {"authenticated": False, "auth_disabled": get_settings().auth_disabled}
    return {
        "authenticated": True,
        "auth_disabled": get_settings().auth_disabled,
        "user_uid": ctx.get("user_uid"),
        "email": ctx.get("user_email"),
        "session_uid": ctx.get("session_uid"),
        # Notices published since this person last accepted. Empty until one is.
        "pending_policies": policies.pending(int(ctx["user_id"])),
    }
