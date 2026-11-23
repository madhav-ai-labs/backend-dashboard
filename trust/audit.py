"""The chain, verified — across every tenant, without reading one.

    audit.integrity()               every tenant's chain, recomputed
    audit.platform_events()         what staff did, from the platform's own chain
    audit.about_account(uid)        staff actions on one account

## `platform.audit.read` does not mean reading a customer's audit log

This is the line the package is built on. A firm's audit log records what its
people did and to which matters — that is their work, and reaching it needs an
approved support grant like everything else. There is no route here that
returns a tenant's audit rows.

What there is instead:

* **Integrity, for everybody.** `verify_chain` recomputes the hash chain for a
  tenant and reports whether it holds and how many rows it checked. Nothing
  leaves the database: the answer is a boolean, a count, and the id of the
  first row that failed. That is the strongest statement a platform can make
  about a customer's audit log, and it needs to read none of it.
* **The platform's own chain**, which is the record of what staff did —
  `organization_id` is the Madhav.ai context, which has no members, so these
  are internal events by construction.
* **Staff actions about one account**, by event type. Only the types the
  Command Center itself writes, so this is the record of what *we* did to
  somebody, not a window onto what they did.

## Why integrity is worth a surface of its own

The chain is only evidence if somebody checks it. `audit_events` has been
hash-chained and trigger-protected since the authorization layer landed, and
until now the only way to verify a tenant's chain was to ask as that tenant.
A platform that cannot answer "are all of them intact" has a tamper-evident
log nobody is evident to.
"""
from __future__ import annotations

import logging
from typing import Any

from Backend.db import fetch_all, fetch_one, table_exists

log = logging.getLogger(__name__)

#: Event types the Command Center writes. `about_account` reads only these, so
#: it is the record of staff action and not a view of somebody's own history.
STAFF_EVENTS: tuple[str, ...] = (
    "PLATFORM_ACCOUNT_SUSPENDED", "PLATFORM_ACCOUNT_REACTIVATED",
    "PLATFORM_ACCOUNT_SESSIONS_REVOKED", "PLATFORM_ACCOUNT_PROFILE_CORRECTED",
    "PLATFORM_MEMBERSHIP_RESTRICTED", "PLATFORM_MEMBERSHIP_RELEASED",
    "PLATFORM_MEMBER_INVITED", "PLATFORM_MEMBER_ROLE_CHANGED",
    "PLATFORM_OWNERSHIP_TRANSFERRED", "PLATFORM_ORGANIZATION_UPDATED",
    "PLATFORM_ORGANIZATION_LIFECYCLE_SET", "PLATFORM_SEAT_LIMIT_CHANGED",
    "PLATFORM_REFUND_REQUESTED", "PLATFORM_REFUND_APPROVED", "PLATFORM_REFUND_REJECTED",
    "PLATFORM_REFUND_COMPLETED", "PLATFORM_COMPLIMENTARY_GRANTED",
    "PLATFORM_COMPLIMENTARY_REVOKED", "PLATFORM_COMPLIMENTARY_LAPSED",
    "PLATFORM_JOB_RETRIED", "PLATFORM_LOCKOUT_CLEARED",
    "PLATFORM_PRIVACY_REQUEST_LOGGED", "PLATFORM_PRIVACY_IDENTITY_VERIFIED",
    "PLATFORM_PRIVACY_STEP_RECORDED", "PLATFORM_PRIVACY_REQUEST_CLOSED",
)


def integrity(*, limit: int = 200) -> dict[str, Any]:
    """Recompute every tenant's chain and report whether it holds.

    Reads no content out: `verify_chain` hashes the fields it already hashed
    when the row was written and compares. What comes back is a boolean, a
    count and — if one failed — the id of the first row that did.

    The platform context is reported beside the tenants rather than among them:
    it is the staff's own chain, and a reader should be able to tell the two
    apart at a glance.
    """
    from Backend.orchestration import audit as audit_stream

    if not table_exists("audit_events"):
        return {"configured": False, "tenants": [], "checked": 0}
    platform_id = _platform_org()
    capped = max(1, min(int(limit), 1000))
    # How many chains exist, as against how many this pass verified.
    #
    # The query below is ordered by event count and capped, so on a deployment
    # with more tenants than the cap the *smallest* chains are never checked.
    # Without this count the reply said `chains: 200` with no total, and the
    # evidence bundle turned that into "all live chains intact" — a compliance
    # document claiming something nobody had looked at. Reporting both numbers
    # is what lets `truncated` below be true instead.
    total = int((fetch_one(
        """
        SELECT count(*) AS n FROM (
            SELECT 1 FROM audit_events GROUP BY COALESCE(organization_id, 0)
        ) AS chains
        """) or {}).get("n") or 0)
    rows = fetch_all(
        """
        SELECT COALESCE(e.organization_id, 0) AS organization_id, count(*) AS events,
               max(e.created_at) AS latest, o.name, o.org_uid::text AS uid,
               o.id IS NOT NULL AS organization_exists
          FROM audit_events e LEFT JOIN organizations o ON o.id = e.organization_id
         GROUP BY COALESCE(e.organization_id, 0), o.id, o.name, o.org_uid
         ORDER BY count(*) DESC
         LIMIT %s
        """,
        [capped])
    tenants, platform, broken, orphaned = [], None, 0, 0
    for row in rows:
        org_id = int(row["organization_id"])
        result = audit_stream.verify_chain(org_id or None)
        exists = bool(row["organization_exists"]) or org_id == 0
        entry = {
            "organization": row["name"] or ("the platform" if org_id == platform_id
                                            else "no organization" if org_id == 0
                                            else "an organization that no longer exists"),
            "organization_uid": row["uid"],
            # Whether the workspace these events belong to is still here. A
            # chain left behind by a removed organization is the commonest
            # reason one fails to verify, and telling the two apart is the
            # difference between a finding and a false alarm.
            "organization_exists": exists,
            "events": int(row["events"]),
            "latest": row["latest"],
            "intact": bool(result["ok"]),
            "checked": int(result["checked"]),
            "first_bad_id": result["first_bad_id"],
        }
        if not result["ok"]:
            if exists:
                broken += 1
            else:
                orphaned += 1
        if platform_id is not None and org_id == platform_id:
            platform = entry
        else:
            tenants.append(entry)
    return {
        "configured": True,
        "tenants": tenants,
        "platform": platform,
        "chains": len(rows),
        # The two numbers that keep this honest. `chains` is what was verified;
        # `total_chains` is what exists. When they differ, the smallest chains
        # were not looked at, and nothing downstream may say "all intact".
        "total_chains": total,
        "truncated": total > len(rows),
        "limit": capped,
        "checked": sum(t["checked"] for t in tenants) + (platform["checked"] if platform else 0),
        # A live workspace whose chain does not verify is the finding this
        # whole surface exists for. One left behind by a removed organization
        # is almost always rows that went with it, which is why they are
        # counted apart rather than summed into a number nobody can act on.
        "broken": broken,
        "broken_orphaned": orphaned,
        "note": "Each chain is recomputed from the fields that were hashed when each row was "
                "written. No audit content is read out: the answer is whether it holds, how many "
                "rows were checked, and the first row that did not. A chain with rows missing "
                "cannot verify — removing a row is tampering — so a chain left behind by a "
                "removed organization is reported separately from a live one.",
    }


def platform_events(*, event_type: str | None = None, limit: int = 100,
                    before_id: int | None = None) -> dict[str, Any]:
    """The platform's own chain: what staff did.

    `organization_id` is the Madhav.ai context, which has no members — so these
    are internal events by construction rather than by a filter somebody could
    get wrong.
    """
    if not table_exists("audit_events"):
        return {"results": [], "has_more": False}
    platform_id = _platform_org()
    if platform_id is None:
        return {"results": [], "has_more": False}
    limit = max(1, min(int(limit), 200))
    rows = fetch_all(
        """
        SELECT e.id, e.event_uid::text AS uid, e.event_type, e.action, e.decision, e.reason_code,
               e.resource_type, e.resource_id, e.created_at, e.metadata,
               u.email AS actor, t.email AS target
          FROM audit_events e
          LEFT JOIN app_users u ON u.id = e.actor_id
          LEFT JOIN app_users t ON t.id = e.target_user_id
         WHERE e.organization_id = %s
           AND (%s::text IS NULL OR e.event_type = %s)
           AND (%s::bigint IS NULL OR e.id < %s)
         ORDER BY e.id DESC
         LIMIT %s
        """,
        [platform_id, event_type, event_type, before_id, before_id, limit + 1])
    more = len(rows) > limit
    rows = rows[:limit]
    return {"results": [{k: v for k, v in row.items() if k != "id"} for row in rows],
            "has_more": more,
            "next_before_id": int(rows[-1]["id"]) if rows and more else None}


def about_account(user_uid: str, *, limit: int = 50) -> list[dict[str, Any]]:
    """What staff did to one account, by event type.

    Only the types the Command Center writes, so this is the record of what we
    did to somebody and not a view of what they did. The wider question — what
    did this person do in their own workspace — is their firm's audit log, and
    reaching it needs an approved support grant.
    """
    if not table_exists("audit_events"):
        return []
    account = fetch_one("SELECT id FROM app_users WHERE user_uid::text = %s", [user_uid])
    if account is None:
        return []
    return fetch_all(
        """
        SELECT e.event_type, e.created_at, e.metadata, e.reason_code,
               u.email AS actor, o.name AS organization
          FROM audit_events e
          LEFT JOIN app_users u ON u.id = e.actor_id
          LEFT JOIN organizations o ON o.id = e.organization_id
         WHERE e.target_user_id = %s AND e.event_type = ANY(%s)
         ORDER BY e.id DESC LIMIT %s
        """,
        [account["id"], list(STAFF_EVENTS), max(1, min(int(limit), 200))])


def activity(*, days: int = 7) -> dict[str, Any]:
    """What the audit stream has been recording, by shape.

    Counts of event types and decisions across every tenant. Useful for seeing
    that the stream is alive — an audit log that quietly stopped being written
    is a failure nothing else notices.
    """
    if not table_exists("audit_events"):
        return {"configured": False}
    days = max(1, min(int(days), 90))
    by_type = fetch_all(
        "SELECT event_type, count(*) AS n FROM audit_events "
        "WHERE created_at > NOW() - make_interval(days => %s) "
        "GROUP BY event_type ORDER BY n DESC LIMIT 40", [days])
    decisions = fetch_all(
        "SELECT COALESCE(decision, 'none') AS decision, count(*) AS n FROM audit_events "
        "WHERE created_at > NOW() - make_interval(days => %s) GROUP BY 1 ORDER BY n DESC", [days])
    newest = fetch_one("SELECT max(created_at) AS latest FROM audit_events")
    return {
        "configured": True,
        "window_days": days,
        "by_event_type": [dict(r) for r in by_type],
        "by_decision": [dict(r) for r in decisions],
        "latest_event_at": (newest or {}).get("latest"),
    }


def _platform_org() -> int | None:
    try:
        from Backend.authz.contexts import platform_context_id

        return platform_context_id()
    except Exception:  # noqa: BLE001
        return None
