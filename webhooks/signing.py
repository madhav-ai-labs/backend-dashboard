"""The signature a firm's automation checks before trusting a delivery.

    Madhav-Signature: t=1764758400,v1=9f86d081884c7d65...

`t` is the unix second the body was signed; `v1` is
`HMAC-SHA256(secret, b"<t>." + body)` in hex. The timestamp is **inside** the
signed message, so it cannot be edited to extend a captured request's life —
which is the whole point of putting it there rather than in a second header.

A receiver verifies by recomputing over the **raw bytes as received**, before
any JSON parsing, and comparing in constant time; then by refusing anything
older than its tolerance. Re-serialising the JSON first is the mistake that
makes signature verification fail intermittently for everyone, because key
order and whitespace are not preserved.

`verify()` here is the reference implementation. The product never calls it —
Madhav signs and does not receive — but it is what `webhooks/docs.py` hands a
firm, and a suite asserts the two agree, so the instructions cannot drift away
from the signature actually sent.
"""
from __future__ import annotations

import hashlib
import hmac
import time

HEADER = "Madhav-Signature"

#: How much clock skew a receiver should accept. Five minutes is the usual
#: tolerance, and it bounds how long a captured delivery stays replayable.
TOLERANCE_SECONDS = 300


class SignatureError(Exception):
    """The signature did not verify, or there is no secret to verify it with."""


def message(timestamp: int, body: bytes) -> bytes:
    """The exact bytes that get signed."""
    return f"{int(timestamp)}.".encode("ascii") + body


def sign(secret: str, body: bytes, *, timestamp: int | None = None) -> tuple[str, int]:
    """Return the header value and the timestamp it was built with."""
    ts = int(timestamp if timestamp is not None else time.time())
    digest = hmac.new(secret.encode("utf-8"), message(ts, body), hashlib.sha256).hexdigest()
    return f"t={ts},v1={digest}", ts


def parse(header: str) -> tuple[int, str]:
    """Split a header value into its timestamp and signature."""
    ts: int | None = None
    sig: str | None = None
    for piece in (header or "").split(","):
        key, _, value = piece.strip().partition("=")
        if key == "t":
            try:
                ts = int(value)
            except ValueError:
                raise SignatureError("The signature timestamp is not a number.") from None
        elif key == "v1":
            sig = value
    if ts is None or not sig:
        raise SignatureError("The signature header is malformed.")
    return ts, sig


def verify(secret: str | None, body: bytes, header: str | None,
           *, tolerance: int = TOLERANCE_SECONDS, now: int | None = None) -> None:
    """The reference receiver. Raises `SignatureError` unless everything holds.

    Order matters: the signature is checked before the timestamp, so a wrong
    secret and a stale delivery cannot be told apart by timing.
    """
    if not secret:
        raise SignatureError("No signing secret is configured.")
    if not header:
        raise SignatureError("No signature was provided.")
    ts, provided = parse(header)
    expected = hmac.new(secret.encode("utf-8"), message(ts, body), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, provided):
        raise SignatureError("The signature did not verify.")
    current = int(now if now is not None else time.time())
    if tolerance and abs(current - ts) > tolerance:
        raise SignatureError("The signature is outside the permitted time window.")
