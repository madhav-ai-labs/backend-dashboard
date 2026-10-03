"""§19 — the L2 application cache, with keys that cannot forget their version.

Madhav.ai is multi-tenant and case-scoped, so a cache key that omits the tenant
or the version can serve one organisation's data to another, or yesterday's
case metadata as today's. That is a much worse failure here than a slow page.
So the key builder refuses to build such a key rather than trusting every call
site to remember.

In-process for now. `CacheBackend` is the seam for Redis (L3) later: the same
`get`/`set`/`delete` against a shared store.
"""
from __future__ import annotations

import threading
import time
from typing import Any, Callable, Protocol


#: Kinds whose value depends on a version of something. Building one of these
#: keys without a version is a programming error, raised immediately.
#:
#: The authorization-adjacent kinds are here deliberately. They used to rely on
#: a 30-second TTL alone, which meant a role change, a plan change or a revoked
#: external-model authorization could still be served from this cache for half
#: a minute after the engine had already stopped honouring it. Keyed by
#: `authz_versions`, a change is visible on the very next request instead — and
#: a call site that forgets the version now fails immediately rather than
#: serving stale authorization.
VERSIONED_KINDS = frozenset({"case", "case_context", "document", "artifact", "research_preset",
                             "permissions", "role", "plan", "identity", "external_llm"})

#: Kinds that must always name a tenant.
TENANT_KINDS = frozenset({"permissions", "role", "plan", "quota_limits", "external_llm", "case",
                          "case_context", "document", "artifact"})

#: The ceiling for anything touching authorization (§19: "short TTL").
PERMISSION_TTL_S = 30.0


def key(kind: str, *, tenant: int | str | None = None, version: int | str | None = None, **parts: Any) -> str:
    if kind in TENANT_KINDS and tenant in (None, ""):
        raise ValueError(f"cache key '{kind}' must include the tenant")
    if kind in VERSIONED_KINDS and version in (None, ""):
        raise ValueError(f"cache key '{kind}' must include a version — an unversioned key can serve stale legal content")
    segments = [kind]
    if tenant not in (None, ""):
        segments.append(f"t{tenant}")
    for name in sorted(parts):
        segments.append(f"{name}={parts[name]}")
    if version not in (None, ""):
        segments.append(f"v{version}")
    return ":".join(str(s) for s in segments)


class CacheBackend(Protocol):
    def get(self, cache_key: str) -> tuple[bool, Any]: ...
    def set(self, cache_key: str, value: Any, ttl_s: float) -> None: ...
    def delete_prefix(self, prefix: str) -> int: ...


class MemoryCache:
    def __init__(self, max_entries: int = 5_000, clock: Callable[[], float] = time.monotonic):
        self._data: dict[str, tuple[float, Any]] = {}
        self._lock = threading.Lock()
        self._max = max_entries
        self._clock = clock
        self.hits = 0
        self.misses = 0

    def get(self, cache_key: str) -> tuple[bool, Any]:
        with self._lock:
            entry = self._data.get(cache_key)
            if entry is None or entry[0] < self._clock():
                if entry is not None:
                    self._data.pop(cache_key, None)
                self.misses += 1
                return False, None
            self.hits += 1
            return True, entry[1]

    def set(self, cache_key: str, value: Any, ttl_s: float) -> None:
        with self._lock:
            if len(self._data) >= self._max:
                # Drop the entries closest to expiry — cheap, and never serves stale.
                for k, _ in sorted(self._data.items(), key=lambda kv: kv[1][0])[: self._max // 10 or 1]:
                    self._data.pop(k, None)
            self._data[cache_key] = (self._clock() + ttl_s, value)

    def delete_prefix(self, prefix: str) -> int:
        with self._lock:
            doomed = [k for k in self._data if k.startswith(prefix)]
            for k in doomed:
                self._data.pop(k, None)
            return len(doomed)

    def clear(self) -> None:
        with self._lock:
            self._data.clear()


_cache: CacheBackend = MemoryCache()


def get_cache() -> CacheBackend:
    return _cache


def cached(cache_key: str, ttl_s: float, loader: Callable[[], Any]) -> Any:
    hit, value = _cache.get(cache_key)
    if hit:
        return value
    value = loader()
    _cache.set(cache_key, value, ttl_s)
    return value


def invalidate(prefix: str) -> int:
    return _cache.delete_prefix(prefix)
