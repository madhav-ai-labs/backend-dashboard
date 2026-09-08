"""Who is making this request.

Services ask for the caller's organization and user *inside* the function body
rather than receiving it as an argument -- roughly forty call sites across nine
modules. Threading a FastAPI ``Depends`` down to them would mean changing every
one of those signatures and every router that calls them.

A ContextVar avoids all of it. `auth.middleware` resolves the session cookie
once per request and sets it here; services keep calling a module-level
function and simply get the right answer. Verified that this survives the hop
into a sync ``def`` route: Starlette runs those in a threadpool via
``anyio.to_thread.run_sync``, which copies the context into the worker thread.

While ``AUTH_DISABLED`` is true (the default) an unset context falls back to
`services.dev_context.get_dev_context`, so the whole application behaves
exactly as it did before authentication existed.
"""
from __future__ import annotations

from contextvars import ContextVar, Token
from typing import Any, Dict, Optional

from Backend.config import get_settings
from Backend.services.dev_context import get_dev_context

# The identity for the request being served on this task, or None outside a
# request (a script, a background job, the test suite).
_ctx: ContextVar[Optional[Dict[str, Any]]] = ContextVar("madhav_identity", default=None)


class NotAuthenticated(Exception):
    """No identity, and no dev fallback because authentication is enabled."""


def set_context(ctx: Dict[str, Any]) -> Token:
    return _ctx.set(ctx)


def reset_context(token: Token) -> None:
    _ctx.reset(token)


def current_context_or_none() -> Optional[Dict[str, Any]]:
    """The resolved identity without the dev fallback -- use this to ask
    'is someone actually signed in?' rather than 'who should I act as?'."""
    ctx = _ctx.get()
    return dict(ctx) if ctx is not None else None


def get_current_context() -> Dict[str, Any]:
    """The organization and user to act as. Never returns None.

    Shape: organization_id, organization_uid, user_id, user_uid, user_email --
    the same keys `get_dev_context()` has always returned, so callers are
    unchanged.
    """
    ctx = _ctx.get()
    if ctx is not None:
        return dict(ctx)
    if get_settings().auth_disabled:
        return get_dev_context()
    raise NotAuthenticated("No authenticated user for this request.")
