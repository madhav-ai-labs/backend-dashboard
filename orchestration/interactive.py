"""§8 — the interactive path: cheap reads never enter the scheduler.

A GET for a case, a list of drafts, a notification count: none of these become
jobs. The only admission they get is a generous per-caller token bucket, in
memory, so one misbehaving client polling in a loop gets a 429 with a
Retry-After instead of degrading the API for everyone else.

The bucket is per identity (the resolved user, or the client address when there
is none) and deliberately large: at the default 1,200 requests a minute a
lawyer clicking through the app never meets it. Expensive work is not limited
here — it goes through the Request Manager's hierarchical quotas.
"""
from __future__ import annotations

import threading
import time

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import JSONResponse

from Backend.config import get_settings

#: Long-lived views are not requests in the rate sense; a reattaching job view
#: or a health probe must never be throttled by the reads around it.
EXEMPT_PREFIXES = ("/health", "/docs", "/openapi.json", "/orchestration/health")


class _Bucket:
    __slots__ = ("tokens", "updated")

    def __init__(self, capacity: float):
        self.tokens = capacity
        self.updated = time.monotonic()


class InteractiveRateLimiter:
    def __init__(self, per_minute: float | None = None):
        self._per_minute = per_minute
        self._buckets: dict[str, _Bucket] = {}
        self._lock = threading.Lock()

    @property
    def per_minute(self) -> float:
        return float(self._per_minute if self._per_minute is not None else get_settings().interactive_rate_per_minute)

    def take(self, key: str) -> float | None:
        """None if allowed; otherwise seconds until the next request would be."""
        capacity = self.per_minute
        if capacity <= 0:
            return None
        rate = capacity / 60.0
        now = time.monotonic()
        with self._lock:
            bucket = self._buckets.get(key)
            if bucket is None:
                if len(self._buckets) > 50_000:
                    self._buckets.clear()
                bucket = self._buckets[key] = _Bucket(capacity)
            bucket.tokens = min(capacity, bucket.tokens + (now - bucket.updated) * rate)
            bucket.updated = now
            if bucket.tokens < 1.0:
                return (1.0 - bucket.tokens) / rate
            bucket.tokens -= 1.0
            return None


limiter = InteractiveRateLimiter()


class InteractiveRateLimitMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request, call_next):
        path = request.url.path
        if request.method == "OPTIONS" or path.startswith(EXEMPT_PREFIXES) or path.endswith("/events"):
            return await call_next(request)
        key = _identity(request)
        wait = limiter.take(key)
        if wait is not None:
            retry = max(1, int(round(wait)))
            return JSONResponse(
                status_code=429,
                headers={"Retry-After": str(retry)},
                content={"detail": "Too many requests in a short time. Please try again in a moment.",
                         "error": {"code": "quota_exceeded", "message": "Too many requests in a short time.",
                                   "retry_after_s": retry, "quota": {"scope": "interactive"}}},
            )
        return await call_next(request)


def _identity(request) -> str:
    try:
        from Backend.auth.context import current_context_or_none

        ctx = current_context_or_none()
        if ctx and ctx.get("user_id") is not None:
            return f"user:{ctx['user_id']}"
    except Exception:
        pass
    cookie = request.cookies.get("madhav_session")
    if cookie:
        return f"session:{hash(cookie)}"
    return f"addr:{request.client.host if request.client else 'unknown'}"
