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

from fastapi import APIRouter, Body, HTTPException, Request, Response
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, Field, field_validator

from Backend.account import deletion as account_deletion
from Backend.auth import challenge, credentials, email_verification, oauth, sessions, throttle
from Backend.auth.context import current_context_or_none
from Backend.auth.credentials import CredentialError
from Backend.auth.middleware import request_meta
from Backend.authz.principal import CONTEXT_COOKIE, ensure_personal_context
from Backend.config import get_settings
from Backend.db import as_jsonb, db_cursor, execute, fetch_one
from Backend.auth import events as auth_events
from Backend.messaging import outbox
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


class RestoreRequest(StrictModel):
    restore_token: str = Field(max_length=600)


class EmailCodeRequest(StrictModel):
    code: str = Field(min_length=1, max_length=20)
    # Given when there is no session: a new account returning its first code.
    email: Optional[str] = Field(default=None, max_length=320)


class EmailResendRequest(StrictModel):
    email: Optional[str] = Field(default=None, max_length=320)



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


def _complete_sign_in(request: Request, response: Response, user: Dict[str, Any]) -> Dict[str, Any]:
    """What a proven identity gets: a session — or, for a closing account, the offer to keep it.

    Reached only after the password (and the second factor, when there is
    one) has been accepted. An account scheduled for deletion is not signed
    in: it is told when it will be removed and handed a token that restores
    it, which is the one thing a closed account may still do.
    """
    if user.get("status") == "deleted":
        pending = account_deletion.restorable(int(user["id"]))
        if pending is None:
            raise HTTPException(status_code=401, detail=BAD_CREDENTIALS)
        credentials.record_success(int(user["id"]))
        return {
            "authenticated": False,
            "account_scheduled_for_deletion": True,
            "purge_after": pending["purge_after"].isoformat(),
            "restore_token": challenge.issue(int(user["id"]), int(user["organization_id"]),
                                             purpose=challenge.RESTORE_ACCOUNT),
        }
    return {**_issue_session(request, response, user), **email_verification.status(int(user["id"]))}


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

    # Everything that can be refused about the form itself is refused first,
    # before the address is looked at, so those answers say nothing about it.
    try:
        credentials.validate_password(payload.password)
    except CredentialError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    # Before the account exists: an account without its acceptances on record
    # is the state this is here to prevent. Raises, naming what is missing.
    required = policies.check_registration([a.model_dump() for a in payload.accepted_policies])

    confirming = email_verification.enforced()
    existing = _find_user(payload.email)
    if existing:
        # An address somebody registered and never confirmed is not theirs to
        # keep: the person registering now may be its real owner. The earlier
        # account could do nothing while it waited, so there is nothing of
        # anyone's work in it; it is removed and the address starts again.
        squatter = email_verification.unverified_holder(payload.email)
        if squatter is None or account_deletion.erase_now(
                squatter, reason="registration was never confirmed")["state"] != "completed":
            if not confirming:
                # With confirmation switched off a new account is signed in
                # on the spot, so there is no answer that would not give this
                # away. That is one of the things the switch costs.
                raise HTTPException(status_code=409, detail="An account with that email already exists.")
            # The address has an account. The caller is told exactly what a
            # new registration is told, and learns nothing; the account's
            # owner is told someone tried, and nothing about them changes.
            throttle.burn(payload.password)          # the work a real registration spends hashing
            email_verification.notify_holder(payload.email, attempt="registration")
            auth_events.record("auth.register_existing", user_id=int(existing["id"]),
                               organization_id=existing.get("organization_id"))
            return _registered(payload.email)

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
    email_verification.start(int(user["id"]), payload.email, purpose="registration",
                             organization_id=int(user["organization_id"]))
    if not confirming:
        return _complete_sign_in(request, response, user)
    # No session yet. One is issued when the code comes back
    # (`POST /auth/email/verify`), which is also what keeps this answer the
    # same as the one given for an address that already has an account.
    return _registered(payload.email)


def _registered(email: str) -> Dict[str, Any]:
    """What registration says — for a new address and for a taken one alike."""
    return {
        "registered": True,
        "authenticated": False,
        "email_verification_required": True,
        "email_verification_to": email_verification.mask(email),
    }


@router.post("/login")
def login(payload: LoginRequest, request: Request, response: Response):
    user = _find_user(payload.email)
    if user and user.get("status") == "deleted":
        # A closed account is unknown here, with one exception: one still
        # inside its grace period may prove who it is, to be offered the
        # restore. Its password is checked exactly like any other.
        closing = account_deletion.restorable(int(user["id"]))
        if closing is not None:
            user["organization_id"] = closing.get("organization_id") or ensure_personal_context(int(user["id"]))
    if not user or not user.get("organization_id"):
        # An address with no account is locked out and timed exactly like one
        # with: otherwise the ninth attempt, or a stopwatch, says which it is.
        if throttle.is_locked(payload.email):
            raise HTTPException(status_code=429, detail="Too many attempts. Try again in a few minutes.")
        throttle.burn(payload.password)
        throttle.record_failure(payload.email)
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

    return _complete_sign_in(request, response, user)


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
        "SELECT id, user_uid::text AS user_uid, email, full_name, status FROM app_users WHERE id = %s",
        [user_id],
    )
    if not user:
        raise HTTPException(status_code=401, detail=BAD_CREDENTIALS)
    user["organization_id"] = claim["organization_id"]
    return _complete_sign_in(request, response, user)


@router.post("/restore")
def restore_account(payload: RestoreRequest, request: Request, response: Response):
    """Keep an account that was scheduled for deletion, and sign in to it.

    The token comes from a sign-in that got as far as a session would have:
    password accepted, second factor accepted. It is good for this and nothing
    else (`challenge.RESTORE_ACCOUNT`), and for five minutes.
    """
    claim = challenge.verify(payload.restore_token, purpose=challenge.RESTORE_ACCOUNT)
    if not claim:
        raise HTTPException(status_code=400, detail="That sign-in attempt expired. Please sign in again.")
    user_id = int(claim["user_id"])
    try:
        outcome = account_deletion.restore(user_id)
    except account_deletion.AccountDeletionError as exc:
        raise HTTPException(status_code=exc.status, detail={"code": exc.code, "message": exc.message})
    user = fetch_one(
        "SELECT id, user_uid::text AS user_uid, email, full_name, status FROM app_users WHERE id = %s", [user_id])
    if not user or user.get("status") != "active":
        raise HTTPException(status_code=401, detail=BAD_CREDENTIALS)
    user["organization_id"] = ensure_personal_context(user_id, display_name=user.get("full_name"))
    return {**_complete_sign_in(request, response, user), "restored": True,
            "items_restored": outcome["items_restored"]}


def _verification_refused(exc: email_verification.VerificationError) -> HTTPException:
    detail: Dict[str, Any] = {"code": exc.code, "message": exc.message}
    headers = None
    if exc.retry_after is not None:
        detail["retry_after_s"] = exc.retry_after
        headers = {"Retry-After": str(exc.retry_after)}
    return HTTPException(status_code=exc.status, detail=detail, headers=headers)


def _session_or_none() -> Optional[Dict[str, Any]]:
    ctx = current_context_or_none()
    return ctx if ctx and ctx.get("user_id") and not ctx.get("anonymous") else None


@router.post("/email/verify")
def verify_email(payload: EmailCodeRequest, request: Request, response: Response):
    """Return the code that was mailed.

    Two callers. A **signed-in** account confirms its own pending address: the
    one it registered with (if it signed in before confirming), or a new one
    it asked for from Settings. A **new account with no session** — the usual
    case, since registration does not sign anyone in — sends the address with
    the code, and gets its first session in reply.

    Without a session every refusal is the same sentence, whatever the cause,
    so the route cannot be used to ask whether an address has an account.
    """
    ctx = _session_or_none()
    if ctx is not None:
        try:
            outcome = email_verification.confirm(int(ctx["user_id"]), payload.code,
                                                 organization_id=ctx.get("organization_id"),
                                                 keep_session_uid=ctx.get("session_uid"))
        except email_verification.VerificationError as exc:
            raise _verification_refused(exc)
        return {**outcome, **email_verification.status(int(ctx["user_id"]))}

    refused = HTTPException(status_code=400, detail={"code": "code_incorrect",
                                                     "message": email_verification.REFUSED})
    try:
        email = _looks_like_email(payload.email or "")
        user_id = email_verification.confirm_registration(email, payload.code)
    except (ValueError, email_verification.VerificationError):
        raise refused
    user = fetch_one(
        "SELECT id, user_uid::text AS user_uid, email, full_name, status FROM app_users WHERE id = %s", [user_id])
    if not user or user.get("status") != "active":
        raise refused
    user["organization_id"] = ensure_personal_context(user_id, display_name=user.get("full_name"))
    return {"verified": True, "purpose": "registration", **_complete_sign_in(request, response, user)}


@router.post("/email/resend")
def resend_email_code(payload: Optional[EmailResendRequest] = Body(default=None)):
    """Ask for a fresh code. Signed in: for the account's own pending address, with the usual limits
    said out loud. Not signed in: for the address given, and the answer is the same whatever happened."""
    ctx = _session_or_none()
    if ctx is not None:
        try:
            return email_verification.resend(int(ctx["user_id"]), organization_id=ctx.get("organization_id"))
        except email_verification.VerificationError as exc:
            raise _verification_refused(exc)
    try:
        email = _looks_like_email((payload.email if payload else "") or "")
    except ValueError:
        raise HTTPException(status_code=422, detail="Enter a valid email address.")
    email_verification.resend_registration(email)
    return {"sent": True, "to": email_verification.mask(email),
            "retry_after_s": email_verification.RESEND_SECONDS,
            "expires_in_seconds": int(email_verification.CODE_TTL.total_seconds())}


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

    `email_delivery` is here for the same reason, and is read by the
    confirm-your-email screen. ⚠️ **That screen said "We sent a message to
    <address>" on a deployment with no `SMTP_HOST`, where no code can ever
    arrive** — so a new account could not be confirmed from the screen at all,
    and the product had sent somebody looking for a message it never wrote. The
    fact belongs on this route rather than on the register response because that
    screen is also reached directly and after a resend, and this is the one call
    it can make without a session.
    """
    ctx = current_context_or_none()
    settings = get_settings()
    if not ctx:
        return {"authenticated": False, "auth_disabled": settings.auth_disabled,
                "email_delivery": outbox.smtp_configured()}
    return {
        "authenticated": True,
        "auth_disabled": settings.auth_disabled,
        "email_delivery": outbox.smtp_configured(),
        "user_uid": ctx.get("user_uid"),
        "email": ctx.get("user_email"),
        "session_uid": ctx.get("session_uid"),
        # Notices published since this person last accepted. Empty until one is.
        "pending_policies": policies.pending(int(ctx["user_id"])),
        # Whether the address is confirmed, and whether the account is waiting on it.
        **email_verification.status(int(ctx["user_id"])),
    }

# ── Social sign-in (Google / Apple) ──────────────────────────────────────────
#
# Added 10 Dec 2026 for LOGIN_SOCIAL_AUTH_HANDOFF.md. The mechanics are in
# `auth/oauth.py`; what lives here is the HTTP shape and the one thing that
# matters most — a successful callback ends in `_issue_session`, the *same*
# function the password path uses, so there is one session mechanism in this
# product and not two.
#
# These need no middleware change: `EXEMPT_PREFIXES` in auth/middleware.py
# already contains "/auth/", which it must, since nobody is signed in yet.


def _oauth_failure(reason: str, next_path: str) -> RedirectResponse:
    """Send the browser back to the sign-in screen with a reason it can show.

    A refusal is not rendered as JSON: the person is in a browser mid-redirect,
    and a raw error body would be a dead end. The code travels as a query
    parameter and the sign-in screen turns it into a sentence; nothing from the
    provider is passed through, only our own codes.
    """
    target = safe_app_path(next_path)
    sep = "&" if "?" in target else "?"
    return RedirectResponse(
        url=f"{get_settings().app_base_url.rstrip('/')}{target}{sep}oauth_error={reason}",
        status_code=303,
    )


def safe_app_path(path: str) -> str:
    """A same-origin app path, or the sign-in screen.

    The frontend has `safeNext` for this; the callback needs the same guarantee
    on the server side, because `next` has travelled through a signed cookie
    and back and must never be able to become an absolute URL to somewhere else.
    """
    candidate = (path or "").strip()
    if not candidate.startswith("/") or candidate.startswith("//"):
        return "/login"
    if "\\" in candidate or "\n" in candidate or "\r" in candidate:
        return "/login"
    return candidate


@router.get("/oauth/providers")
def oauth_providers() -> Dict[str, Any]:
    """Which social providers can actually be used on this deployment.

    The sign-in screen asks this rather than hard-coding two buttons, so a
    provider lights up when its credentials are set with no frontend change,
    and a provider that cannot work says why in words the screen shows.
    """
    return {"providers": oauth.all_provider_states()}


@router.get("/oauth/{provider}/start")
def oauth_start(provider: str, response: Response, next: str = "/") -> Any:
    """Begin a social sign-in: set the signed state cookie, redirect out."""
    try:
        url, state_cookie = oauth.begin(provider, next_path=safe_app_path(next))
    except oauth.OAuthError as exc:
        raise HTTPException(status_code=exc.status, detail={"code": exc.code, "message": exc.message})
    redirect = RedirectResponse(url=url, status_code=303)
    s = get_settings()
    # httpOnly: the verifier inside is not the browser's business. Lax, because
    # the provider sends the browser back by a top-level GET (Google) or a
    # form POST (Apple) -- and a POST from another site does NOT carry a Lax
    # cookie, which is why Apple's callback reads it from the body instead.
    redirect.set_cookie(
        oauth.STATE_COOKIE, state_cookie,
        httponly=True, secure=s.session_cookie_secure, samesite="lax",
        max_age=oauth.STATE_TTL_SECONDS, path=oauth.STATE_COOKIE_PATH,
    )
    return redirect


@router.get("/oauth/{provider}/callback")
async def oauth_callback_get(provider: str, request: Request, response: Response) -> Any:
    """Google's callback: a top-level GET carrying `code` and `state`."""
    return await _oauth_callback(
        provider, request, response,
        code=request.query_params.get("code") or "",
        state=request.query_params.get("state") or "",
        error=request.query_params.get("error") or "",
    )


@router.post("/oauth/{provider}/callback")
async def oauth_callback_post(provider: str, request: Request, response: Response) -> Any:
    """Apple's callback: `response_mode=form_post`, so the values arrive in a form body.

    ⚠️ A cross-site POST does **not** carry a `SameSite=Lax` cookie, which is
    why this is a real difference and not a tidier spelling of the GET. The
    state cookie is therefore unavailable here, and `_oauth_callback` falls
    back to the `state` the provider echoes. Two routes rather than one
    `api_route` with both methods, because that generates one OpenAPI operation
    id for both and FastAPI warns about the collision — and this project's rule
    is to read `app.openapi()` before writing a reader, so the document is kept
    clean.
    """
    form = await request.form()
    return await _oauth_callback(
        provider, request, response,
        code=str(form.get("code") or ""),
        state=str(form.get("state") or ""),
        error=str(form.get("error") or ""),
    )


async def _oauth_callback(provider: str, request: Request, response: Response, *,
                          code: str, state: str, error: str) -> Any:
    """Finish a social sign-in.

    Every refusal redirects to the sign-in screen with one of our own codes;
    none of the provider's text is forwarded.
    """

    cookie = request.cookies.get(oauth.STATE_COOKIE)
    # Read `next` only from the signed cookie, never from the query string: the
    # provider controls what it sends back, the cookie is ours.
    next_path = "/login"
    try:
        if error:
            # The person declined at the provider, or the provider refused. Not
            # an error of ours; say so plainly and send them back.
            raise oauth.OAuthError("declined", "Sign-in was not completed.")
        verified = oauth.consume_state(cookie, state, provider)
        next_path = verified["next"]
        claims = oauth.exchange(provider, code, verified["verifier"])
        outcome = oauth.resolve(provider, claims)

        if outcome["action"] == "register":
            user = _register_via_provider(provider, claims)
        else:
            user = fetch_one(
                "SELECT id, user_uid::text AS user_uid, email, full_name, status FROM app_users "
                "WHERE id = %s", [int(outcome["user_id"])])
            if not user:
                raise oauth.OAuthError("exchange_failed", "That account could not be opened.")
            user["organization_id"] = ensure_personal_context(int(user["id"]))

        if user.get("status") == "deleted":
            # A closing account is not signed in by a social button: the restore
            # path is deliberately the password screen's, which can prove intent.
            raise oauth.OAuthError("account_closing",
                                   "That account is scheduled for deletion.")

        result = _issue_session(request, response, user)
        auth_events.record(f"auth.oauth.{provider}", user_id=int(user["id"]),
                           organization_id=int(user["organization_id"]))
        redirect = RedirectResponse(
            url=f"{get_settings().app_base_url.rstrip('/')}{safe_app_path(next_path)}",
            status_code=303)
        # The session cookie was set on `response`, which this redirect replaces
        # -- carry the headers over or the person arrives signed out.
        for key, value in response.raw_headers:
            if key.decode().lower() == "set-cookie":
                redirect.raw_headers.append((key, value))
        redirect.delete_cookie(oauth.STATE_COOKIE, path=oauth.STATE_COOKIE_PATH)
        _ = result
        return redirect
    except oauth.OAuthError as exc:
        failure = _oauth_failure(exc.code, next_path)
        failure.delete_cookie(oauth.STATE_COOKIE, path=oauth.STATE_COOKIE_PATH)
        return failure


def _register_via_provider(provider: str, claims: Dict[str, Any]) -> Dict[str, Any]:
    """Create an account for a provider identity nobody here has yet.

    Mirrors `register` exactly but for two differences, each deliberate:
    `auth_provider` records the provider rather than 'password', and the
    address is marked **confirmed** without a code being sent -- because the
    provider has already asserted `email_verified`, which `oauth.resolve` has
    checked, and mailing a code to an address Google just proved would be
    theatre. No password is set: this account signs in by its provider until
    somebody sets one through the ordinary account screens.
    """
    if not get_settings().allow_registration:
        raise oauth.OAuthError("registration_closed",
                               "New accounts are not being created on this deployment.",
                               status=403)
    email = str(claims.get("email") or "").strip().lower()
    full_name = str(claims.get("name") or "").strip() or email.split("@")[0]
    rows = execute(
        """
        INSERT INTO app_users(email, full_name, auth_provider, auth_provider_uid, status, metadata)
        VALUES (%s, %s, %s, %s, 'active', %s)
        RETURNING id, user_uid::text AS user_uid, email, full_name, status
        """,
        [email, full_name, provider, str(claims["sub"]),
         as_jsonb({"source": f"oauth:{provider}"})],
        returning=True,
    )
    user = rows[0]
    user["organization_id"] = ensure_personal_context(int(user["id"]), display_name=full_name)
    # commit=True is load-bearing: db_cursor defaults to NOT committing, so
    # without it the address would be left unconfirmed and this account could
    # not sign in at all.
    with db_cursor(commit=True) as cur:
        email_verification.mark_verified(cur, int(user["id"]), email, via=f"oauth:{provider}",
                                         organization_id=int(user["organization_id"]))
    oauth.link(int(user["id"]), provider, str(claims["sub"]), email, True)
    auth_events.record("auth.register", user_id=int(user["id"]),
                       organization_id=int(user["organization_id"]))
    return user
