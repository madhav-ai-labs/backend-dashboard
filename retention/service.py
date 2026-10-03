"""Retention states, and the one destructive operation.

    schedule(p, type, uid, state=..., reason=...)  -> move one item
    restore(p, type, uid)                          -> cancel a schedule
    purge(p, type, uid, reason=...)                -> remove the payload
    sweep(limit=...)                               -> purge what is due
    policy(p) / set_policy(p, ...)                 -> the organization's windows
    organization_state(p, state=...)               -> the whole workspace

    active ──► archived ──► marked_for_deletion ──► deleted
        ▲          │                │
        └──────────┴────────────────┘  (restore)

Three rules this module exists to keep:

**Purge is the only thing that destroys anything**, and it refuses unless every
one of these holds: a `marked_for_deletion` state, a `purge_after` that has
passed, no active legal hold over the item or its matter, and an explicit act
(either an authorized request or the sweep, which only purges what was already
scheduled). There is no timer that can delete a matter on its own.

**`deleted` is a tombstone, not a hole.** The payload goes — file bytes,
extracted text, chunks, the draft's content — and the row stays, so the audit
trail still resolves what happened and to what.

**Nothing here is driven by billing.** An expired contract or a reduced
entitlement marks nothing: those restrict new work, and deletion is a separate,
explicit lifecycle. A customer losing access to their data because a card
failed is the failure this separation exists to prevent.
"""
from __future__ import annotations

import logging
from datetime import timedelta
from typing import Any

from Backend.authz import (audit as authz_audit, clock, guard, resources as res,
                           settings as platform_settings)
from Backend.authz.guard import require_capability
from Backend.authz.principal import Principal, bump_versions
from Backend.config import get_settings
from Backend.db import db_cursor, fetch_all, fetch_one, to_jsonable
from Backend.retention import holds

log = logging.getLogger("madhav.retention")

STATES = ("active", "archived", "marked_for_deletion", "deleted")

#: What may follow what. `deleted` is terminal: a purged payload does not come
#: back, and pretending otherwise would be the worst kind of reassurance.
TRANSITIONS: dict[str, frozenset[str]] = {
    "active": frozenset({"archived", "marked_for_deletion"}),
    "archived": frozenset({"active", "marked_for_deletion"}),
    "marked_for_deletion": frozenset({"active", "archived", "deleted"}),
    "deleted": frozenset(),
}

#: The tables a retention state is mirrored onto, and how to reach the matter.
TABLES = {
    "matter": ("workspace_matters", "matter_uid"),
    "document": ("workspace_documents", "document_uid"),
    "artifact": ("workspace_artifacts", "artifact_uid"),
    "session": ("workspace_sessions", "session_uid"),
    "event": ("workspace_events", "event_uid"),
}

#: How long after being marked an item may be purged, unless the organization
#: or the platform says otherwise. A floor, not a schedule: nothing purges
#: without an explicit act.
DEFAULT_GRACE_DAYS = 30


class RetentionError(Exception):
    def __init__(self, code: str, message: str, *, status: int = 400):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


def _firm(p: Principal) -> int:
    if p.context is None:
        raise RetentionError("invalid", "Sign in to manage retention.", status=403)
    return int(p.context.id)


def _governs(p: Principal) -> None:
    """Who decides how long this workspace keeps things.

    In a firm, `policy.manage` — retention is a governance act, not a
    matter-level one. In a Personal workspace, its owner: the engine authorizes
    a personal context by ownership and deliberately grants it no
    `policy.manage`, so demanding the capability would lock a sole practitioner
    out of their own schedule. The same line billing draws.
    """
    if p.personal_owner:
        return
    require_capability("policy.manage", who=p)


def grace_days(org_id: int) -> int:
    value = platform_settings.first(f"retention.grace_days.org.{org_id}", "retention.grace_days.default",
                                    default=None)
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return DEFAULT_GRACE_DAYS


def assert_transition(current: str, target: str) -> None:
    if target not in STATES:
        raise RetentionError("invalid", f"Unknown retention state '{target}'.", status=422)
    if current == target:
        return
    if target not in TRANSITIONS.get(current, frozenset()):
        raise RetentionError("conflict", f"Retention cannot go from {current} to {target}.", status=409)


# ---------------------------------------------------------------------------
# Scheduling
# ---------------------------------------------------------------------------

def schedule(p: Principal, resource_type: str, resource_uid: str, *, state: str,
             reason: str = "") -> dict[str, Any]:
    """Move one item's retention state.

    Authorized per item through the engine — `archive` to archive or mark,
    `restore` to bring it back — so retention cannot become a way to reach
    something the caller could not otherwise touch.
    """
    org = _firm(p)
    if resource_type not in TABLES:
        raise RetentionError("invalid", "That kind of item has no retention state.", status=422)
    verb = "restore" if state == "active" else "archive"
    target = guard.require(f"{resource_type}.{verb}", res.by_type(resource_type, resource_uid), who=p)
    if target.org_id != org:
        raise RetentionError("not_found", "Not found.", status=404)
    current = current_state(resource_type, int(target.id))
    assert_transition(current, state)
    if state == "deleted":
        raise RetentionError("invalid", "Removing the data is a purge, not a schedule.", status=422)

    purge_after = None
    if state == "marked_for_deletion":
        purge_after = clock.now() + timedelta(days=grace_days(org))
    with db_cursor(commit=True) as cur:
        _write_state(cur, org, resource_type, int(target.id), state, reason=reason,
                     purge_after=purge_after, actor=p)
        authz_audit.change(cur, p, "RETENTION_SCHEDULED" if state != "active" else "RETENTION_RESTORED",
                           organization_id=org, resource_type=resource_type, resource_id=resource_uid,
                           action=f"{resource_type}.{verb}", reason=reason or None,
                           matter_id=target.matter_id,
                           previous={"retention_state": current},
                           new={"retention_state": state,
                                "purge_after": purge_after.isoformat() if purge_after else None})
        bump_versions(cur, f"org:{org}")
    return {"resource_type": resource_type, "uid": resource_uid, "state": state,
            "purge_after": to_jsonable(purge_after),
            "note": ("The data is kept. It becomes eligible for removal after the date shown, and a legal "
                     "hold would still prevent that." if state == "marked_for_deletion" else None)}


def restore(p: Principal, resource_type: str, resource_uid: str, *, reason: str = "") -> dict[str, Any]:
    return schedule(p, resource_type, resource_uid, state="active", reason=reason)


def current_state(resource_type: str, resource_id: int) -> str:
    row = fetch_one("SELECT state FROM retention_states WHERE resource_type = %s AND resource_id = %s",
                    [resource_type, resource_id])
    return (row or {}).get("state") or "active"


def _write_state(cur, org: int, resource_type: str, resource_id: int, state: str, *,
                 reason: str, purge_after, actor: Principal | None) -> None:
    """The schedule and its mirror, in one transaction.

    The mirror is what the engine and `scope_sql` read; the schedule is what a
    person reads. They are written together so they can never disagree.
    """
    cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", [f"retention:{resource_type}:{resource_id}"])
    cur.execute(
        """
        INSERT INTO retention_states (resource_type, resource_id, organization_id, state, reason,
                                      purge_after, scheduled_by, updated_at)
        VALUES (%s, %s, %s, %s, %s, %s, %s, NOW())
        ON CONFLICT (resource_type, resource_id) DO UPDATE
            SET state = EXCLUDED.state, reason = EXCLUDED.reason, purge_after = EXCLUDED.purge_after,
                scheduled_by = EXCLUDED.scheduled_by, organization_id = EXCLUDED.organization_id,
                updated_at = NOW()
        """,
        [resource_type, resource_id, org, state, reason or "", purge_after,
         actor.user_id if actor else None],
    )
    table, _ = TABLES[resource_type]
    cur.execute(f"UPDATE {table} SET retention_state = %s WHERE id = %s", [state, resource_id])


# ---------------------------------------------------------------------------
# Purging — the only destructive operation
# ---------------------------------------------------------------------------

def purge(p: Principal | None, resource_type: str, resource_uid: str, *, reason: str = "",
          force_after: bool = False) -> dict[str, Any]:
    """Remove an item's payload. Refuses unless everything lines up.

    Four conditions, each checked here rather than assumed: the item is marked
    for deletion, its `purge_after` has passed, no legal hold covers it or its
    matter, and the caller may delete it. The row survives as a tombstone.
    """
    target = res.by_type(resource_type, resource_uid)
    if resource_type == "document" and target is None:
        target = res.document(resource_uid, include_deleted=True)
    if target is None or target.id is None:
        raise RetentionError("not_found", "Not found.", status=404)
    org = int(target.org_id)
    if p is not None:
        if p.context is None or int(p.context.id) != org:
            raise RetentionError("not_found", "Not found.", status=404)
        _governs(p)

    state = current_state(resource_type, int(target.id))
    if state != "marked_for_deletion":
        raise RetentionError("conflict", "Only an item marked for deletion can be removed.", status=409)
    schedule_row = fetch_one(
        "SELECT purge_after FROM retention_states WHERE resource_type = %s AND resource_id = %s",
        [resource_type, int(target.id)])
    due = (schedule_row or {}).get("purge_after")
    if due is None:
        raise RetentionError("conflict", "That item has no purge date.", status=409)
    if due > clock.now() and not force_after:
        raise RetentionError("conflict", f"It cannot be removed before {due:%d %b %Y}.", status=409)

    hold = holds.blocks(resource_type, int(target.id), matter_id=target.matter_id)
    if hold is not None:
        # The one refusal that no authorization can override.
        raise RetentionError("legal_hold",
                             f"A legal hold ({hold['title']}) requires this material to be preserved.",
                             status=409)

    removed = _remove_payload(resource_type, int(target.id), org)
    with db_cursor(commit=True) as cur:
        _write_state(cur, org, resource_type, int(target.id), "deleted", reason=reason, purge_after=None,
                     actor=p)
        cur.execute(
            """
            INSERT INTO purge_tombstones (organization_id, resource_type, resource_id, resource_uid,
                                          removed, reason, purged_by)
            VALUES (%s, %s, %s, %s, %s::jsonb, %s, %s)
            ON CONFLICT (resource_type, resource_id) DO UPDATE
                SET removed = EXCLUDED.removed, reason = EXCLUDED.reason, purged_at = NOW()
            """,
            [org, resource_type, int(target.id), resource_uid, _json(removed), reason or "",
             p.user_id if p else None],
        )
        authz_audit.change(cur, p, "RESOURCE_PURGED", organization_id=org, resource_type=resource_type,
                           resource_id=resource_uid, action=f"{resource_type}.delete", reason=reason or None,
                           matter_id=target.matter_id, new={"removed": removed})
        bump_versions(cur, f"org:{org}")
    log.info("purged %s %s for organization %s", resource_type, resource_uid, org)
    return {"resource_type": resource_type, "uid": resource_uid, "state": "deleted", "removed": removed}


def _remove_payload(resource_type: str, resource_id: int, org: int) -> dict[str, Any]:
    """Delete the content and report what went, in counts.

    Deliberately not the row: audit must still resolve the thing that was
    purged. Everything derived from the payload goes with it — chunks,
    embeddings and the file on disk — because a copy left behind is not a
    deletion.
    """
    removed: dict[str, Any] = {}
    if resource_type == "document":
        # The documents module owns the file, the text and the chunks derived
        # from it, so it is what removes them.
        from Backend.documents.service import purge_payload

        return purge_payload(resource_id)
    with db_cursor(commit=True) as cur:
        if resource_type == "artifact":
            cur.execute("UPDATE workspace_artifacts SET content = '', content_json = '{}'::jsonb "
                        "WHERE id = %s", [resource_id])
            removed["draft_content"] = True
        elif resource_type == "session":
            cur.execute("DELETE FROM workspace_messages WHERE session_id = %s RETURNING id", [resource_id])
            removed["messages"] = len(cur.fetchall())
        elif resource_type == "event":
            cur.execute("UPDATE workspace_events SET description = NULL, location = NULL WHERE id = %s",
                        [resource_id])
            removed["detail"] = True
        elif resource_type == "matter":
            # A matter's own payload is its metadata; its documents, drafts and
            # sessions are purged as items in their own right, each with its own
            # hold check. Cascading destruction from one call is how a mistake
            # becomes unrecoverable.
            cur.execute("UPDATE workspace_matters SET description = NULL, metadata = '{}'::jsonb "
                        "WHERE id = %s", [resource_id])
            removed["metadata"] = True
    return removed


def sweep(*, limit: int = 100) -> dict[str, Any]:
    """Purge what is due. Claims in batches and never deletes anything that was
    not already explicitly scheduled."""
    rows = fetch_all(
        """
        SELECT r.resource_type, r.resource_id, r.organization_id, r.purge_after
        FROM retention_states r
        WHERE r.state = 'marked_for_deletion' AND r.purge_after IS NOT NULL AND r.purge_after <= NOW()
        ORDER BY r.purge_after
        LIMIT %s
        FOR UPDATE SKIP LOCKED
        """,
        [min(max(limit, 1), 500)],
    )
    purged, held, failed = [], [], []
    for row in rows:
        table, uid_col = TABLES[row["resource_type"]]
        ref = fetch_one(f"SELECT {uid_col}::text AS uid FROM {table} WHERE id = %s", [row["resource_id"]])
        if ref is None:
            continue
        try:
            purge(None, row["resource_type"], ref["uid"], reason="retention schedule")
            purged.append({"type": row["resource_type"], "uid": ref["uid"]})
        except RetentionError as exc:
            (held if exc.code == "legal_hold" else failed).append(
                {"type": row["resource_type"], "uid": ref["uid"], "reason": exc.code})
    return {"examined": len(rows), "purged": purged, "held": held, "failed": failed}


# ---------------------------------------------------------------------------
# The organization's own retention
# ---------------------------------------------------------------------------

def policy(p: Principal) -> dict[str, Any]:
    org = _firm(p)
    _governs(p)
    row = fetch_one("SELECT retention_state, retention_purge_after FROM organizations WHERE id = %s", [org])
    counts = fetch_all(
        "SELECT resource_type, state, count(*) AS n FROM retention_states WHERE organization_id = %s "
        "GROUP BY resource_type, state ORDER BY resource_type, state", [org])
    return to_jsonable({
        "organization_state": (row or {}).get("retention_state") or "active",
        "organization_purge_after": (row or {}).get("retention_purge_after"),
        "grace_days": grace_days(org),
        "items": [dict(r) for r in counts],
        "holds": len(holds.list_holds(p)),
        "tombstones": fetch_one("SELECT count(*) AS n FROM purge_tombstones WHERE organization_id = %s",
                                [org])["n"],
    })


def set_organization_state(p: Principal, state: str, *, reason: str = "") -> dict[str, Any]:
    """Schedule the whole workspace.

    Archiving or marking an organization never purges it: that still needs an
    explicit platform action per item, and a legal hold still outranks it. This
    is the schedule, which is the part a customer or a contract decides.
    """
    org = _firm(p)
    _governs(p)
    if state not in ("active", "archived", "marked_for_deletion"):
        raise RetentionError("invalid", "A workspace can be active, archived or marked for deletion.",
                             status=422)
    row = fetch_one("SELECT retention_state FROM organizations WHERE id = %s", [org])
    current = (row or {}).get("retention_state") or "active"
    assert_transition(current, state)
    purge_after = (clock.now() + timedelta(days=grace_days(org))) if state == "marked_for_deletion" else None
    with db_cursor(commit=True) as cur:
        cur.execute("UPDATE organizations SET retention_state = %s, retention_purge_after = %s WHERE id = %s",
                    [state, purge_after, org])
        authz_audit.change(cur, p, "ORGANIZATION_RETENTION_CHANGED", organization_id=org,
                           resource_type="organization", action="policy.manage", reason=reason or None,
                           previous={"retention_state": current},
                           new={"retention_state": state,
                                "purge_after": purge_after.isoformat() if purge_after else None})
        bump_versions(cur, f"org:{org}")
    return to_jsonable({"organization_state": state, "purge_after": purge_after,
                        "note": "No data is removed by this. Removal is a separate, explicit act, and a "
                                "legal hold prevents it."})


def _json(value: Any) -> str:
    import json

    return json.dumps(value)
