"""One id per request, readable from anywhere that request runs.

An incident is reconstructed by joining three things: the access log, the audit
stream and whatever error the user was shown. Without a shared id those are
three unrelated lists. The middleware mints the id, sets it here, echoes it in
`X-Request-ID`, and the audit writers and error bodies read it back.

A ContextVar for the same reason `auth/context.py` uses one: Starlette copies
the context into the threadpool a sync route runs in, so nothing has to pass
the id down by hand.
"""
from __future__ import annotations

import re
import secrets
from contextvars import ContextVar, Token

_request_id: ContextVar[str | None] = ContextVar("madhav_request_id", default=None)

#: What an inbound id must look like to be adopted. Anything else is replaced,
#: so a caller cannot write arbitrary text into the logs through a header.
_ACCEPTABLE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")


def new_request_id() -> str:
    return secrets.token_hex(8)


def adopt(candidate: str | None) -> str:
    """The inbound id if it is well formed, otherwise a fresh one."""
    if candidate and _ACCEPTABLE.match(candidate):
        return candidate
    return new_request_id()


def set_request_id(value: str) -> Token:
    return _request_id.set(value)


def reset_request_id(token: Token) -> None:
    _request_id.reset(token)


def get_request_id() -> str | None:
    """The current request's id, or None outside a request (a script, a job)."""
    return _request_id.get()


def client_address(scope, hops: int | None = None) -> str | None:
    """The address a request came from, as far as this deployment can know it.

    `X-Forwarded-For` is written by whoever sends the request, so it is only
    read when the deployment says how many proxies it sits behind
    (`TRUSTED_PROXY_HOPS`). Each trusted proxy appends the address it saw, so
    the client is that many entries from the right; anything further left is
    the sender's own claim and is ignored. With no trusted proxy the socket's
    peer is the only address that cannot be chosen by the caller.
    """
    if hops is None:
        from Backend.config import get_settings

        hops = int(get_settings().trusted_proxy_hops)
    if hops > 0:
        for key, value in scope.get("headers", []):
            if key.lower() != b"x-forwarded-for":
                continue
            entries = [part.strip() for part in value.decode("latin-1").split(",") if part.strip()]
            if entries:
                return entries[-hops] if len(entries) >= hops else entries[0]
    client = scope.get("client")
    return client[0] if client else None
