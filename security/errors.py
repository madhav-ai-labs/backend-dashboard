"""What an unexpected failure is allowed to say.

A driver message names tables, hosts and file paths. A provider error can echo
the prompt it was given. Neither belongs in a response body, and both were
reaching one: `detail=str(exc)` on a 500 is the whole of a Postgres error.

So the rule is one sentence. **An exception the code did not raise on purpose
tells the client a reference, and tells the log everything.** The reference is
the request id, which is what makes "quote this number to support" useful.

Messages a service raises deliberately (`ValueError("Unknown classification.")`,
a `BooleanQueryError`) are written for the user and stay as they are.
"""
from __future__ import annotations

import logging
from typing import Any

from Backend.security.request_context import get_request_id

GENERIC_MESSAGE = "Something went wrong on our side. Please try again."


def reference() -> str | None:
    return get_request_id()


def public_error(code: str = "internal", message: str = GENERIC_MESSAGE) -> dict[str, Any]:
    """The `detail` of an error response: a code, a sentence and a reference."""
    body: dict[str, Any] = {"code": code, "message": message}
    ref = reference()
    if ref:
        body["reference"] = ref
    return body


def report(log: logging.Logger, exc: BaseException, what: str) -> dict[str, Any]:
    """Log the failure in full, and return what the client may be told.

    `what` is a short operator-facing label ("corpus search", "draft refine").
    It goes to the log, never to the client.
    """
    log.error("%s failed [ref %s]: %s: %s", what, reference() or "-", type(exc).__name__, exc,
              exc_info=exc)
    return public_error()


def safe_message(exc: BaseException, fallback: str) -> str:
    """A user-facing sentence for a failure inside a stream or a diagnostics block.

    Never the exception's own text. The fallback names what failed in the
    user's terms, and the reference lets support find the rest.
    """
    ref = reference()
    return f"{fallback} (reference {ref})" if ref else fallback
