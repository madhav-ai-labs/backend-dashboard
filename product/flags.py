"""Feature flags: whether a surface is offered, never who may use it.

    flags.enabled("drafting.ribbon_v2", organization_id=7)
    flags.set_state(actor, "drafting.ribbon_v2", state="targeted", reason=…)
    flags.target(actor, key, scope="organization", subject=7, enabled=True, reason=…)

## A flag is not a security boundary

This is the sentence the specifications repeat and the one that is easiest to
break by accident, so it is held in four places rather than asserted once:

1. `feature_flags.key` may not begin with `platform.` — a CHECK constraint, so
   a flag can never be mistaken for a capability key even by a hand-written
   INSERT.
2. `create()` refuses a key that collides with any organization capability,
   platform capability or allowance in `authz/registry.py`. Three key spaces,
   one namespace check.
3. Nothing under `authz/` imports this module. `scratchpad/registry_check.py`
   reads the source and fails if that changes, which is the only kind of
   assurance that survives a refactor nobody remembers.
4. There is no `require_flag`. A flag answers a boolean about a *surface*; it
   has no principal, no resource and no scope, and the moment something used
   one in place of `guard.require_capability` the engine would have been
   bypassed by a row in a table an operations engineer edits at speed during
   an incident.

A flag that is off hides something. It never reveals one.

## Why there is no percentage rollout

A flag that is on for an unpredictable fraction of requests makes a bug report
impossible to reproduce — the reporter and the person reading the report are
not in the same bucket, and neither of them can tell. Every real need here is
"this firm first, then the rest", which targeting expresses exactly. `state` is
`off`, `targeted` or `on`, and nothing is random.

## Exclusions win

A target may say *not* this one. So a flag can be on for everybody with one
firm held back — during an incident, or at a customer's request — without
turning the whole rollout off. On a flag that is `on`, only exclusions are
read; on a `targeted` one, an inclusion is needed and an exclusion still wins.
"""
from __future__ import annotations

import logging
from typing import Any

from Backend.authz import registry as authz_registry
from Backend.db import db_cursor, fetch_all, fetch_one, table_exists
from Backend.governance import sensitive

log = logging.getLogger(__name__)

KINDS = ("rollout", "operational", "kill_switch")
STATES = ("off", "targeted", "on")
SCOPES = ("organization", "user", "plan")

MAX_TARGET_HOURS = 24 * 90


class FlagError(Exception):
    def __init__(self, code: str, message: str, *, status: int = 422):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


def available() -> bool:
    return table_exists("feature_flags")


# ---------------------------------------------------------------------------
# The namespace rule
# ---------------------------------------------------------------------------

def _reserved_keys() -> frozenset[str]:
    """Every name that already means "may do" rather than "is offered"."""
    return frozenset(authz_registry.CAPABILITIES) \
        | frozenset(authz_registry.PLATFORM_CAPABILITIES) \
        | frozenset(authz_registry.ALLOWANCES)


def _check_key(key: str) -> str:
    key = (key or "").strip().lower()
    if not key:
        raise FlagError("invalid", "A flag key looks like 'area.thing'.")
    # The namespace rule is checked before the shape rule on purpose. An
    # allowance name has no dot in it, so the shape rule would refuse
    # 'corpus_search' with a message about punctuation and leave the author
    # thinking 'corpus.search' was what was wanted.
    if key.startswith("platform."):
        raise FlagError(
            "reserved",
            "A flag key may not start with 'platform.'. That prefix belongs to the permission "
            "vocabulary, and a flag does not grant permission to anything.")
    if key in _reserved_keys():
        raise FlagError(
            "reserved",
            f"'{key}' is already a capability or an allowance. A flag decides whether a surface "
            "is offered; whether someone may use it is the engine's answer, and sharing the name "
            "would make the two indistinguishable at a glance.")
    if "." not in key:
        raise FlagError("invalid", "A flag key looks like 'area.thing'.")
    return key


# ---------------------------------------------------------------------------
# Evaluation
# ---------------------------------------------------------------------------

def _plan_for(organization_id: int | None) -> str | None:
    if organization_id is None or not table_exists("org_entitlements"):
        return None
    row = fetch_one("SELECT plan_code FROM org_entitlements WHERE organization_id = %s",
                    [organization_id])
    return row["plan_code"] if row else None


def enabled(key: str, *, organization_id: int | None = None, user_id: int | None = None,
            plan_code: str | None = None) -> bool:
    """Is this surface offered to this subject?

    False for a flag that does not exist, and False when the table is absent.
    A surface nobody has decided to offer is not offered — a flag that defaulted
    to on would turn "we have not got to it" into a release.
    """
    if not available():
        return False
    if plan_code is None:
        plan_code = _plan_for(organization_id)
    row = fetch_one(
        """
        SELECT f.state,
               COALESCE((SELECT bool_or(NOT t.enabled) FROM feature_flag_targets t
                          WHERE t.flag_id = f.id
                            AND (t.expires_at IS NULL OR t.expires_at > NOW())
                            AND ((t.scope = 'organization' AND t.organization_id = %s)
                              OR (t.scope = 'user' AND t.user_id = %s)
                              OR (t.scope = 'plan' AND t.plan_code = %s))), FALSE) AS excluded,
               COALESCE((SELECT bool_or(t.enabled) FROM feature_flag_targets t
                          WHERE t.flag_id = f.id
                            AND (t.expires_at IS NULL OR t.expires_at > NOW())
                            AND ((t.scope = 'organization' AND t.organization_id = %s)
                              OR (t.scope = 'user' AND t.user_id = %s)
                              OR (t.scope = 'plan' AND t.plan_code = %s))), FALSE) AS included
          FROM feature_flags f
         WHERE f.key = %s
        """,
        [organization_id, user_id, plan_code, organization_id, user_id, plan_code, key],
    )
    if row is None:
        return False
    if row["excluded"]:
        return False
    if row["state"] == "on":
        return True
    if row["state"] == "targeted":
        return bool(row["included"])
    return False


def evaluate(*, organization_id: int | None = None, user_id: int | None = None) -> dict[str, bool]:
    """Every flag, resolved for one subject. One query's worth of work per flag,
    and flags are counted in tens, so this is the shape a client should ask for
    rather than one call per flag."""
    if not available():
        return {}
    keys = [r["key"] for r in fetch_all("SELECT key FROM feature_flags ORDER BY key")]
    plan_code = _plan_for(organization_id)
    return {k: enabled(k, organization_id=organization_id, user_id=user_id, plan_code=plan_code)
            for k in keys}


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------

def listing(*, kind: str | None = None, state: str | None = None) -> list[dict[str, Any]]:
    if not available():
        return []
    return fetch_all(
        """
        SELECT f.flag_uid::text AS uid, f.key, f.name, f.description, f.kind, f.state,
               f.capability_key, f.updated_at,
               (SELECT count(*) FROM feature_flag_targets t
                 WHERE t.flag_id = f.id AND t.enabled
                   AND (t.expires_at IS NULL OR t.expires_at > NOW())) AS included,
               (SELECT count(*) FROM feature_flag_targets t
                 WHERE t.flag_id = f.id AND NOT t.enabled
                   AND (t.expires_at IS NULL OR t.expires_at > NOW())) AS excluded
          FROM feature_flags f
         WHERE (%s::text IS NULL OR f.kind = %s)
           AND (%s::text IS NULL OR f.state = %s)
         ORDER BY f.key
        """,
        [kind, kind, state, state],
    )


def detail(key: str) -> dict[str, Any] | None:
    if not available():
        return None
    flag = fetch_one(
        "SELECT id, flag_uid::text AS uid, key, name, description, kind, state, capability_key, "
        "created_at, updated_at FROM feature_flags WHERE key = %s", [key])
    if flag is None:
        return None
    flag_id = flag.pop("id")
    # Targets name an organization or a person, so this is read by staff who
    # hold the flags capability and nothing here reveals a customer's work —
    # only that a workspace exists and is in or out of a rollout.
    targets = fetch_all(
        """
        SELECT t.scope, t.organization_id, o.name AS organization, t.user_id, u.email AS user_email,
               t.plan_code, t.enabled, t.expires_at, t.reason, t.created_at
          FROM feature_flag_targets t
          LEFT JOIN organizations o ON o.id = t.organization_id
          LEFT JOIN app_users u ON u.id = t.user_id
         WHERE t.flag_id = %s
         ORDER BY t.scope, t.id
        """,
        [flag_id],
    )
    events = fetch_all(
        "SELECT e.event, e.from_state, e.to_state, e.detail, e.created_at, u.email AS actor "
        "FROM feature_flag_events e LEFT JOIN app_users u ON u.id = e.actor_id "
        "WHERE e.flag_id = %s ORDER BY e.id DESC LIMIT 100", [flag_id])
    live = [t for t in targets if t["expires_at"] is None or t["expires_at"] > _now()]
    return {**flag, "targets": targets, "live_targets": len(live), "events": events}


def _now():
    from datetime import datetime, timezone

    return datetime.now(timezone.utc)


# ---------------------------------------------------------------------------
# Writing
# ---------------------------------------------------------------------------

def _audit(cur, event: str, actor_id: int | None, key: str, metadata: dict[str, Any]) -> None:
    from Backend.authz.contexts import platform_context_id
    from Backend.orchestration import audit

    audit.write(cur, event, organization_id=platform_context_id(), actor_id=actor_id,
                resource_type="feature_flag", resource_id=key, metadata=metadata)


def create(actor, *, key: str, name: str, description: str | None = None,
           kind: str = "rollout", capability_key: str | None = None) -> dict[str, Any]:
    # The permission before anything is said about this deployment. A 501
    # naming an unapplied schema file is a fact somebody with no permission has
    # no business learning, and relying on the router to ask first is the
    # fragility `sensitive.gate` exists to remove.
    sensitive.gate(actor, "platform.flags.change")
    if not available():
        raise FlagError("not_configured", "Feature flags are not installed on this deployment.",
                        status=501)
    key = _check_key(key)
    if kind not in KINDS:
        raise FlagError("invalid", f"Kind must be one of {', '.join(KINDS)}.")
    name = (name or "").strip()
    if len(name) < 3:
        raise FlagError("invalid", "Give the flag a name somebody else would recognise.")
    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            INSERT INTO feature_flags (key, name, description, kind, capability_key,
                                       created_by, updated_by)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (key) DO NOTHING
            RETURNING id, flag_uid::text AS uid, state
            """,
            [key, name, description, kind, capability_key, actor.user_id, actor.user_id],
        )
        row = cur.fetchone()
        if row is None:
            raise FlagError("conflict", "A flag with that key already exists.", status=409)
        cur.execute(
            "INSERT INTO feature_flag_events (flag_id, event, to_state, detail, actor_id) "
            "VALUES (%s, 'created', %s, %s, %s)",
            [row["id"], row["state"], name, actor.user_id])
        _audit(cur, "PLATFORM_FLAG_CREATED", actor.user_id, key, {"kind": kind, "state": row["state"]})
    # A new flag starts off. Creating one must never be the same action as
    # turning it on: somebody reviewing what changed should see two decisions.
    return {"uid": row["uid"], "key": key, "state": row["state"]}


def set_state(actor, key: str, *, state: str, reason: str) -> dict[str, Any]:
    sensitive.gate(actor, "platform.flags.change")
    if not available():
        raise FlagError("not_configured", "Feature flags are not installed on this deployment.",
                        status=501)
    if state not in STATES:
        raise FlagError("invalid", f"State must be one of {', '.join(STATES)}.")
    reason = (reason or "").strip()
    if len(reason) < 10:
        raise FlagError("invalid", "Say why in at least 10 characters.")
    with db_cursor(commit=True) as cur:
        # Read the old state first and lock the row. A subquery in RETURNING
        # would read the statement's own snapshot, which is a subtlety nobody
        # should have to know to trust an audit trail.
        cur.execute("SELECT id, state FROM feature_flags WHERE key = %s FOR UPDATE", [key])
        row = cur.fetchone()
        if row is None:
            raise FlagError("not_found", "No such flag.", status=404)
        was = row["state"]
        cur.execute("UPDATE feature_flags SET state = %s, updated_by = %s, updated_at = NOW() "
                    "WHERE id = %s", [state, actor.user_id, row["id"]])
        cur.execute(
            "INSERT INTO feature_flag_events (flag_id, event, from_state, to_state, detail, actor_id) "
            "VALUES (%s, 'state_changed', %s, %s, %s, %s)",
            [row["id"], was, state, reason[:500], actor.user_id])
        _audit(cur, "PLATFORM_FLAG_CHANGED", actor.user_id, key,
               {"from": was, "to": state, "reason": reason[:500]})
    return {"key": key, "state": state, "was": was}


def _target_sql(columns: str, scope: str) -> str:
    """One statement per scope, written out rather than built from the caller's
    value. `scope` is validated against `SCOPES` before it reaches here, so
    interpolating it would be safe — and writing the three out means nobody has
    to establish that it is, now or after the next edit."""
    return f"""
        INSERT INTO feature_flag_targets
            (flag_id, scope, organization_id, user_id, plan_code, enabled, reason,
             created_by, expires_at)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s,
                CASE WHEN %s::int IS NULL THEN NULL
                     ELSE NOW() + make_interval(hours => %s) END)
        ON CONFLICT ({columns}) WHERE scope = '{scope}'
        DO UPDATE SET enabled = EXCLUDED.enabled, reason = EXCLUDED.reason,
                      created_by = EXCLUDED.created_by, expires_at = EXCLUDED.expires_at,
                      created_at = NOW()
        RETURNING id, expires_at
    """


#: One target per subject per flag. Changing a decision replaces the row rather
#: than leaving two whose precedence a reader would have to work out, which is
#: what the partial unique indexes per scope are there for.
_TARGET_SQL: dict[str, str] = {
    "organization": _target_sql("flag_id, organization_id", "organization"),
    "user": _target_sql("flag_id, user_id", "user"),
    "plan": _target_sql("flag_id, plan_code", "plan"),
}


def target(actor, key: str, *, scope: str, subject: int | str, enabled_for: bool = True,
           reason: str, ttl_hours: int | None = None) -> dict[str, Any]:
    """Put one organization, person or plan in or out of a flag.

    `ttl_hours` makes the target temporary. It is read with
    `expires_at > NOW()` in the WHERE clause and only tidied by housekeeping —
    the rule the whole repository follows, because a sweeper that never runs
    must not be able to extend anything.
    """
    sensitive.gate(actor, "platform.flags.change")
    if not available():
        raise FlagError("not_configured", "Feature flags are not installed on this deployment.",
                        status=501)
    if scope not in SCOPES:
        raise FlagError("invalid", f"Scope must be one of {', '.join(SCOPES)}.")
    reason = (reason or "").strip()
    if len(reason) < 10:
        raise FlagError("invalid", "Say why in at least 10 characters.")
    hours = None if ttl_hours is None else max(1, min(int(ttl_hours), MAX_TARGET_HOURS))

    org_id = user_id = None
    plan_code = None
    if scope == "organization":
        org_id = int(subject)
    elif scope == "user":
        user_id = int(subject)
    else:
        plan_code = str(subject)

    with db_cursor(commit=True) as cur:
        cur.execute("SELECT id FROM feature_flags WHERE key = %s", [key])
        flag = cur.fetchone()
        if flag is None:
            raise FlagError("not_found", "No such flag.", status=404)
        cur.execute(
            _TARGET_SQL[scope],
            [flag["id"], scope, org_id, user_id, plan_code, enabled_for, reason,
             actor.user_id, hours, hours],
        )
        row = cur.fetchone()
        cur.execute(
            "INSERT INTO feature_flag_events (flag_id, event, detail, actor_id) "
            "VALUES (%s, %s, %s, %s)",
            [flag["id"], "targeted" if enabled_for else "excluded",
             f"{scope}:{subject} - {reason}"[:500], actor.user_id])
        _audit(cur, "PLATFORM_FLAG_TARGETED", actor.user_id, key,
               {"scope": scope, "enabled": enabled_for, "expires_at": str(row["expires_at"] or "")})
    return {"key": key, "scope": scope, "enabled": enabled_for, "expires_at": row["expires_at"]}


def untarget(actor, key: str, *, scope: str, subject: int | str) -> dict[str, Any]:
    sensitive.gate(actor, "platform.flags.change")
    if not available():
        raise FlagError("not_configured", "Feature flags are not installed on this deployment.",
                        status=501)
    if scope not in SCOPES:
        raise FlagError("invalid", f"Scope must be one of {', '.join(SCOPES)}.")
    with db_cursor(commit=True) as cur:
        cur.execute("SELECT id FROM feature_flags WHERE key = %s", [key])
        flag = cur.fetchone()
        if flag is None:
            raise FlagError("not_found", "No such flag.", status=404)
        cur.execute(
            """
            DELETE FROM feature_flag_targets
             WHERE flag_id = %s AND scope = %s
               AND (organization_id = %s OR user_id = %s OR plan_code = %s)
            RETURNING id
            """,
            [flag["id"], scope,
             int(subject) if scope == "organization" else None,
             int(subject) if scope == "user" else None,
             str(subject) if scope == "plan" else None],
        )
        removed = len(cur.fetchall() or [])
        if removed:
            cur.execute(
                "INSERT INTO feature_flag_events (flag_id, event, detail, actor_id) "
                "VALUES (%s, 'untargeted', %s, %s)",
                [flag["id"], f"{scope}:{subject}", actor.user_id])
            _audit(cur, "PLATFORM_FLAG_TARGETED", actor.user_id, key,
                   {"scope": scope, "removed": True})
    return {"key": key, "scope": scope, "removed": removed}


def prune(cur, *, keep_days: int = 30) -> int:
    """Drop targets that expired a while ago. Housekeeping only: every read
    carries its own expiry test, so an expired target is already inert."""
    if not available():
        return 0
    cur.execute(
        "DELETE FROM feature_flag_targets WHERE expires_at IS NOT NULL "
        "AND expires_at < NOW() - make_interval(days => %s)", [keep_days])
    return cur.rowcount or 0
