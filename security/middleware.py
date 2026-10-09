"""The controls every request passes, whoever it is from.

Raw ASGI, like `auth/middleware.py`, and for the same reason: it has to set a
ContextVar that the route (and the threadpool a sync route runs in) can read.

It sits between CORS and authentication, on purpose. Inside CORS, so a refusal
issued here still carries the CORS headers and reaches the browser as a
readable error rather than an opaque network failure. Outside authentication,
so a 401 gets the same headers and the same request id as everything else.

Four jobs, in the order a request meets them:

1. **Request id.** Minted or adopted, set for the request, echoed back.
2. **Origin check.** A state-changing request that names an `Origin` this
   deployment does not list is refused. The session cookie is `SameSite=Lax`,
   which already stops a cross-site POST carrying it; this is the second lock,
   and the one that still holds if a deployment has to run with
   `SAMESITE=none`. A request with no `Origin` at all is not a browser's
   cross-site request and is let through (scripts, server components, webhooks).
3. **Anonymous rate limit.** Sign-in, registration, the external viewer and
   invitation links are reachable without a session, so the per-user bucket in
   `orchestration/interactive.py` does not protect them: a caller with no
   session is one address sharing 1,200 requests a minute. These paths get a
   much smaller bucket per address.
4. **Response headers**, and a last-resort handler so an exception nobody
   caught answers with a reference instead of a stack trace.
"""
from __future__ import annotations

import json
import logging

from Backend.config import get_settings
from Backend.orchestration.interactive import InteractiveRateLimiter
from Backend.security import request_context
from Backend.security.errors import public_error

log = logging.getLogger("madhav.security")

UNSAFE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})

#: Reached without a session, so limited by address rather than by user.
ANONYMOUS_PREFIXES: tuple[str, ...] = ("/auth/login", "/auth/register", "/auth/email/", "/auth/restore",
                                       "/external/open", "/external/verify", "/invitations/")

#: Server-to-server, authenticated by signature, and never sent by a browser.
ORIGIN_EXEMPT_PREFIXES: tuple[str, ...] = ("/billing/webhooks/",)

#: Swagger's page loads its script and stylesheet from a CDN.
_DOCS_PREFIXES: tuple[str, ...] = ("/docs", "/redoc", "/openapi.json")

_API_CSP = b"default-src 'none'; frame-ancestors 'none'"

class _AnonymousLimiter(InteractiveRateLimiter):
    """The same token bucket, sized from its own setting. Zero switches it off."""

    @property
    def per_minute(self) -> float:
        return float(get_settings().anonymous_rate_per_minute)


anonymous_limiter = _AnonymousLimiter()


def _header(scope, name: bytes) -> str | None:
    for key, value in scope.get("headers", []):
        if key.lower() == name:
            return value.decode("latin-1")
    return None


def _client_address(scope) -> str:
    return request_context.client_address(scope) or "unknown"


def origin_allowed(origin: str | None) -> bool:
    """Whether a request naming this `Origin` may change state."""
    if not origin or origin == "null":
        # No Origin: not a browser's cross-site request. `null` is what a
        # sandboxed document or a file:// page sends; it never has the cookie.
        return origin != "null"
    allowed = get_settings().cors_origins
    if "*" in allowed:
        # Credentials are off in that configuration (see config.py), so there
        # is no ambient authority for a foreign origin to borrow.
        return True
    return origin.rstrip("/") in {o.rstrip("/") for o in allowed}


async def _send_json(send, status: int, body: dict, extra: list[tuple[bytes, bytes]]) -> None:
    payload = json.dumps(body).encode("utf-8")
    await send({"type": "http.response.start", "status": status,
                "headers": [(b"content-type", b"application/json"),
                            (b"content-length", str(len(payload)).encode("latin-1")), *extra]})
    await send({"type": "http.response.body", "body": payload})


class SecurityMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        request_id = request_context.adopt(_header(scope, b"x-request-id"))
        token = request_context.set_request_id(request_id)
        path = scope["path"]
        method = scope.get("method", "GET")
        started = False
        secure = bool(get_settings().session_cookie_secure)
        base_headers: list[tuple[bytes, bytes]] = [
            (b"x-request-id", request_id.encode("latin-1")),
            (b"x-content-type-options", b"nosniff"),
            (b"x-frame-options", b"DENY"),
            (b"referrer-policy", b"no-referrer"),
            (b"permissions-policy", b"camera=(), microphone=(), geolocation=()"),
        ]
        if secure:
            base_headers.append((b"strict-transport-security", b"max-age=31536000; includeSubDomains"))

        async def send_with_headers(message):
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
                headers = list(message.get("headers", []))
                present = {key.lower() for key, _ in headers}
                for key, value in base_headers:
                    if key not in present:
                        headers.append((key, value))
                if not path.startswith(_DOCS_PREFIXES):
                    # An API response is data for a client, never a page to
                    # cache or to render. A route that needs otherwise (a file,
                    # an event stream) says so itself and is left alone.
                    if b"cache-control" not in present:
                        headers.append((b"cache-control", b"no-store"))
                    if b"content-security-policy" not in present:
                        headers.append((b"content-security-policy", _API_CSP))
                message = {**message, "headers": headers}
            await send(message)

        try:
            if method in UNSAFE_METHODS and not path.startswith(ORIGIN_EXEMPT_PREFIXES):
                origin = _header(scope, b"origin")
                if not origin_allowed(origin):
                    log.warning("refused %s %s from origin %r [ref %s]", method, path, origin, request_id)
                    await _send_json(send_with_headers, 403, {"detail": public_error(
                        "origin_not_allowed", "This request did not come from the Madhav.ai app.")}, [])
                    return

            if method != "OPTIONS" and path.startswith(ANONYMOUS_PREFIXES):
                wait = anonymous_limiter.take(f"anon:{_client_address(scope)}")
                if wait is not None:
                    retry = max(1, int(round(wait)))
                    await _send_json(send_with_headers, 429, {"detail": {
                        **public_error("too_many_requests",
                                       "Too many attempts from this network. Please wait a moment."),
                        "retry_after_s": retry}}, [(b"retry-after", str(retry).encode("latin-1"))])
                    return

            await self.app(scope, receive, send_with_headers)
        except Exception as exc:  # the last resort: nothing below handled it
            log.error("unhandled error on %s %s [ref %s]: %s: %s", method, path, request_id,
                      type(exc).__name__, exc, exc_info=exc)
            if started:
                raise
            await _send_json(send_with_headers, 500, {"detail": public_error()}, [])
        finally:
            request_context.reset_request_id(token)
