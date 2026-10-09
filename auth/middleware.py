"""Resolve the session cookie once per request, and guard the API.

Raw ASGI rather than ``@app.middleware("http")``. The decorator form wraps
Starlette's BaseHTTPMiddleware, which runs the downstream app in a task it
spawns; a plain ASGI class calls it in the same task, so the ContextVar set
here is unambiguously the one the endpoint reads. It also lets a 401 be written
directly instead of being manufactured through ``call_next``.

Enforcement lives here rather than on sixteen routers: one exempt list, one
place to audit. While ``AUTH_DISABLED`` is true nothing is ever rejected -- the
cookie is still resolved if present, so signing in works before the flag is
flipped, but an anonymous request falls through to the dev identity exactly as
it always has.
"""
from __future__ import annotations

import json
from http.cookies import SimpleCookie
from typing import Iterable

from starlette.concurrency import run_in_threadpool

from Backend.auth import context as auth_context
from Backend.auth.sessions import SESSION_COOKIE, resolve_session
from Backend.authz import principal as authz_principal
from Backend.authz.principal import CONTEXT_COOKIE
from Backend.config import get_settings
from Backend.services.dev_context import get_dev_context

#: The external share viewer's API. Its own cookie, its own principal.
EXTERNAL_PREFIX = "/external/"
#: Set as the identity on external routes so nothing falls back to the dev user.
ANONYMOUS_MARKER: dict = {"anonymous": True}

# Reachable without a session even when authentication is on: the endpoints you
# need in order to get a session, and the ones a load balancer or /docs calls.
EXEMPT_PREFIXES: tuple[str, ...] = (
    "/auth/",
    "/health",
    "/docs",
    "/redoc",
    "/openapi.json",
    "/admin/health/full",   # the reachability probe (it hides detail from non-staff)
    "/favicon.ico",
    "/external/",
    # An invitation can be previewed before signing in; accepting it needs a
    # session, which the route itself requires.
    "/invitations/",
    # The payment provider's webhook. It has no session and cannot have one:
    # its authentication is the HMAC signature over the raw body, checked
    # before anything else happens, and the uniqueness of the provider's event
    # id. It does no work and echoes nothing before that check passes.
    "/billing/webhooks/",
    # The terms and the privacy notice are read before there is an account.
    # Accepting one needs a session, which that route itself requires.
    "/policies",
)
EXEMPT_EXACT: tuple[str, ...] = ("/", "/auth")


def _is_exempt(path: str) -> bool:
    return path in EXEMPT_EXACT or path.startswith(EXEMPT_PREFIXES)


# What an account may reach while it is still waiting on the code mailed to its
# address: confirming it, asking for another, signing out, reading the notices,
# and answering an invitation (which is itself mailed to the address, so
# accepting it confirms it). Everything else answers 403 `email_unverified`.
UNVERIFIED_PREFIXES: tuple[str, ...] = (
    "/auth/", "/policies", "/health", "/docs", "/redoc", "/openapi.json", "/favicon.ico",
    "/admin/health/full", "/invitations/",
)


def _held_at_the_door(ctx: dict, path: str) -> bool:
    if not ctx.get("email_unverified"):
        return False
    s = get_settings()
    if s.auth_disabled or not s.email_verification_required:
        return False
    return not (path in EXEMPT_EXACT or path.startswith(UNVERIFIED_PREFIXES))


async def _reject_unverified(send) -> None:
    body = json.dumps({"detail": {"code": "email_unverified",
                                  "message": "Confirm your email address to continue."}}).encode("utf-8")
    await send({"type": "http.response.start", "status": 403,
                "headers": [(b"content-type", b"application/json"),
                            (b"content-length", str(len(body)).encode("latin-1"))]})
    await send({"type": "http.response.body", "body": body})


def _cookie_value(headers: Iterable[tuple[bytes, bytes]], name: str) -> str:
    for key, value in headers:
        if key.lower() != b"cookie":
            continue
        jar = SimpleCookie()
        try:
            jar.load(value.decode("latin-1"))
        except Exception:
            continue
        if name in jar:
            return jar[name].value
    return ""


def _client_ip(scope) -> str | None:
    from Backend.security.request_context import client_address

    return client_address(scope)


def _user_agent(scope) -> str | None:
    for key, value in scope.get("headers", []):
        if key.lower() == b"user-agent":
            return value.decode("latin-1")[:400]
    return None


async def _reject(send) -> None:
    # Shaped like FastAPI's own error body so the frontend's apiFetch unwraps
    # `detail.message` the same way it does for every other failure.
    body = json.dumps(
        {"detail": {"code": "not_authenticated", "message": "Sign in to continue."}}
    ).encode("utf-8")
    await send(
        {
            "type": "http.response.start",
            "status": 401,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode("latin-1")),
            ],
        }
    )
    await send({"type": "http.response.body", "body": body})


class AuthMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        # Preflight carries no cookies and must never be answered with a 401,
        # or the browser reports a CORS failure instead of the real problem.
        if scope.get("method") == "OPTIONS":
            await self.app(scope, receive, send)
            return

        headers = scope.get("headers", [])
        path = scope["path"]
        principal_scope = authz_principal.open_request_scope()
        try:
            if path.startswith(EXTERNAL_PREFIX):
                # The external viewer's own world: only the external session
                # cookie counts here, and no dev fallback ever applies. The
                # external routes resolve and check that principal themselves.
                reset = auth_context.set_context(ANONYMOUS_MARKER)
                try:
                    await self.app(scope, receive, send)
                finally:
                    auth_context.reset_context(reset)
                return

            token = _cookie_value(headers, SESSION_COOKIE)
            ctx = None
            if token:
                # psycopg2 is synchronous; resolving on the event loop would
                # stall every other request in flight.
                ctx = await run_in_threadpool(resolve_session, token)

            if ctx is None and not get_settings().auth_disabled and not _is_exempt(path):
                await _reject(send)
                return

            if ctx is not None and _held_at_the_door(ctx, path):
                await _reject_unverified(send)
                return

            if ctx is None and get_settings().auth_disabled:
                ctx = dict(get_dev_context())

            if ctx is None:
                await self.app(scope, receive, send)
                return

            # The context this request runs in: the hinted one if the user may
            # work there, else the session's, else their Personal context.
            hint = _cookie_value(headers, CONTEXT_COOKIE) or None
            try:
                ctx = await run_in_threadpool(apply_context, ctx, hint)
            except Exception:
                # Without a resolvable context nothing tenant-scoped may run.
                await _reject_context(send)
                return

            reset = auth_context.set_context(ctx)
            try:
                await self.app(scope, receive, send)
            finally:
                auth_context.reset_context(reset)
        finally:
            authz_principal.close_request_scope(principal_scope)


def apply_context(ctx: dict, hint: str | None) -> dict:
    """Replace the session's organization with the validated active context."""
    from Backend.db import fetch_one

    org_id = authz_principal.resolve_context(int(ctx["user_id"]), hint_uid=hint,
                                             session_org_id=ctx.get("organization_id"))
    out = dict(ctx)
    if org_id != ctx.get("organization_id"):
        row = fetch_one("SELECT org_uid::text AS uid FROM organizations WHERE id = %s", [org_id]) or {}
        out["organization_uid"] = row.get("uid") or ""
    out["organization_id"] = org_id
    return out


async def _reject_context(send) -> None:
    body = json.dumps(
        {"detail": {"code": "context_unavailable", "message": "Your workspace could not be opened."}}
    ).encode("utf-8")
    await send({"type": "http.response.start", "status": 403,
                "headers": [(b"content-type", b"application/json"),
                            (b"content-length", str(len(body)).encode("latin-1"))]})
    await send({"type": "http.response.body", "body": body})


def request_meta(scope_or_request) -> dict:
    """User-agent and IP for a new session row, from a FastAPI Request."""
    scope = getattr(scope_or_request, "scope", scope_or_request)
    return {"user_agent": _user_agent(scope), "ip_address": _client_ip(scope)}
