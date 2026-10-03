"""Platform settings: the knobs the Madhav.ai team turns, stored as data.

    get(key, default)           -> the stored value, or the default
    get_int(key, default)       -> the same, coerced
    put(cur, key, value, by=)   -> write one setting in the caller's transaction
    many(prefix)                -> every setting under a prefix

`platform_settings` already held the external-share durations; this is the
generic accessor, so grace periods, retention windows, bulk caps and
self-serve switches are **configurable rather than hardcoded** — the standing
requirement that a commercial policy must be changeable without a deployment.

Reading is deliberately uncached: these are read on administrative paths and at
transition time, not on the hot request path, and a stale grace period would be
a confusing way to lose a day of access.
"""
from __future__ import annotations

from typing import Any

from Backend.db import as_jsonb, fetch_all, fetch_one


def get(key: str, default: Any = None) -> Any:
    row = fetch_one("SELECT value FROM platform_settings WHERE key = %s", [key])
    return row["value"] if row else default


def get_int(key: str, default: int) -> int:
    value = get(key, None)
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def get_bool(key: str, default: bool = False) -> bool:
    value = get(key, None)
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    return default


def many(prefix: str) -> dict[str, Any]:
    rows = fetch_all("SELECT key, value FROM platform_settings WHERE key LIKE %s ORDER BY key", [f"{prefix}%"])
    return {r["key"]: r["value"] for r in rows}


def put(cur, key: str, value: Any, *, updated_by: int | None = None) -> None:
    """Write one setting. Takes the caller's cursor so the change commits with
    whatever audited action is making it."""
    cur.execute(
        "INSERT INTO platform_settings (key, value, updated_by, updated_at) VALUES (%s, %s, %s, NOW()) "
        "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_by = EXCLUDED.updated_by, "
        "updated_at = NOW()",
        [key, as_jsonb(value), updated_by],
    )


def first(*keys: str, default: Any = None) -> Any:
    """The first key that has a value. Lets a per-plan or per-organization
    setting override a global one without the caller writing the fallback
    chain out each time."""
    for key in keys:
        value = get(key, None)
        if value is not None:
            return value
    return default
