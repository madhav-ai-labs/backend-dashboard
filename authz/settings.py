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


def note_reason(cur, reason: str | None) -> None:
    """Say why the settings written next in this transaction are changing.

    The history of `platform_settings` is kept by a trigger
    (`schema/platform_registry.sql`), not by this module — which is what makes
    it a guarantee rather than a convention, since a script or a psql session is
    captured too. A trigger cannot know a reason, so the reason is left where it
    can read one: a transaction-local setting, set with `set_config(..., true)`
    so it is reverted on commit or rollback and can never leak onto the next
    user of a pooled connection.

    Call it before `put`, in the same transaction. A writer that says nothing
    leaves the reason NULL rather than having a sentence invented for it.
    """
    cur.execute("SELECT set_config('madhav.setting_reason', %s, true)", [(reason or "")[:500]])


def put(cur, key: str, value: Any, *, updated_by: int | None = None,
        reason: str | None = None) -> None:
    """Write one setting. Takes the caller's cursor so the change commits with
    whatever audited action is making it."""
    if reason:
        note_reason(cur, reason)
    cur.execute(
        "INSERT INTO platform_settings (key, value, updated_by, updated_at) VALUES (%s, %s, %s, NOW()) "
        "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_by = EXCLUDED.updated_by, "
        "updated_at = NOW()",
        [key, as_jsonb(value), updated_by],
    )


def versioned() -> bool:
    """Whether this deployment keeps a history of settings changes."""
    from Backend.db import table_exists

    return table_exists("platform_setting_versions")


def history(key: str | None = None, *, limit: int = 100) -> list[dict[str, Any]]:
    """What a setting used to be, newest first.

    Empty rather than an error when the table is absent: a deployment that has
    not applied `platform_registry.sql` has no history, which is different from
    a history of nothing happening, and the caller is told which by `versioned()`.
    """
    if not versioned():
        return []
    return fetch_all(
        """
        SELECT v.key, v.version, v.value, v.previous_value, v.reason, v.changed_at,
               u.email AS changed_by
          FROM platform_setting_versions v
          LEFT JOIN app_users u ON u.id = v.changed_by
         WHERE (%s::text IS NULL OR v.key = %s)
         ORDER BY v.changed_at DESC, v.id DESC
         LIMIT %s
        """,
        [key, key, max(1, min(limit, 500))],
    )


def rollback(cur, key: str, version: int, *, updated_by: int | None = None,
             reason: str | None = None) -> dict[str, Any] | None:
    """Put a setting back to an earlier recorded value.

    A rollback is a *new* version, not an erasure: the version it restores stays
    in the history and so does the value it replaced. "It was changed and
    changed back" is the fact an incident review needs, and a rollback that
    tidied up after itself would hide the first change entirely.
    """
    if not versioned():
        return None
    row = fetch_one(
        "SELECT value FROM platform_setting_versions WHERE key = %s AND version = %s",
        [key, int(version)])
    if row is None:
        return None
    put(cur, key, row["value"], updated_by=updated_by,
        reason=reason or f"Rolled back to version {int(version)}.")
    return {"key": key, "restored_version": int(version), "value": row["value"]}


def first(*keys: str, default: Any = None) -> Any:
    """The first key that has a value. Lets a per-plan or per-organization
    setting override a global one without the caller writing the fallback
    chain out each time."""
    for key in keys:
        value = get(key, None)
        if value is not None:
            return value
    return default
