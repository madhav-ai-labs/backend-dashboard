"""One clock for authorization: the database's.

Grants, assignments, shares and trials get their start and end times from the
database (`NOW()`), and are compared against "now" in Python. Two clocks —
an application host and a database container — drift apart by milliseconds
or more, and at a boundary that decides access: a grant written a moment ago
looks as if it has not started yet, or an expired share looks alive. So every
authorization time comparison uses the database's time, estimated from a
measured offset refreshed every minute.
"""
from __future__ import annotations

import threading
import time
from datetime import datetime, timedelta, timezone

from Backend.db import fetch_one

_REFRESH_S = 60.0
_lock = threading.Lock()
_offset = timedelta(0)
_measured_at = -1e9


def _measure() -> None:
    # The sample with the shortest round trip bounds the error most tightly.
    global _offset, _measured_at
    best: tuple[timedelta, timedelta] | None = None
    for _ in range(3):
        before = datetime.now(timezone.utc)
        row = fetch_one("SELECT clock_timestamp() AS t")
        after = datetime.now(timezone.utc)
        rtt = after - before
        sample = row["t"] - (before + rtt / 2)
        if best is None or rtt < best[0]:
            best = (rtt, sample)
    _offset = best[1]
    _measured_at = time.monotonic()


def now() -> datetime:
    """The database's current time."""
    if time.monotonic() - _measured_at > _REFRESH_S:
        with _lock:
            if time.monotonic() - _measured_at > _REFRESH_S:
                try:
                    _measure()
                except Exception:
                    # Keep the last known offset; a failed measurement must not
                    # fail an authorization that the rest of the request can serve.
                    pass
    return datetime.now(timezone.utc) + _offset


def offset() -> timedelta:
    now()
    return _offset
