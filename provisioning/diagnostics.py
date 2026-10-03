"""Platform diagnostics: the state of an account, and nothing of its work.

    organization_states(...)          -> one row per organization, states only
    organization_diagnostics(uid)     -> the seven axes for one, composed

This answers "what is going on with this customer?" without reading anything
belonging to them. That distinction is the whole design:

* **States and counts are operational.** Lifecycle, access mode, entitlement
  version, billing status, seat numbers, provisioning runs, how many legal holds
  exist — these describe an account platform staff are responsible for running,
  and the console cannot work without them.
* **Records are theirs.** The member list, their audit chain, a per-user access
  review, anything with a matter or client name in it — those stay behind
  `/platform/support`, where a two-person-approved grant is required and every
  single read is logged against it.

So nothing here selects from `workspace_*`. Not even a matter count: "this firm
has three matters" is still a fact about a lawyer's practice, and the rule for
this module is that it says nothing about anyone's work. The static scanner in
`scratchpad/authz_leakage_check.py` keeps it that way.

Reads only. Provisioning *state* is written by `provisioning/service.py` and
organization state by `authz/lifecycle.py` — never from here, and never from a
router.
"""
from __future__ import annotations

import uuid
from typing import Any

from Backend.authz import seats
from Backend.db import fetch_all, fetch_one, to_jsonable


def looks_like_uid(value: str) -> bool:
    """Guard the uuid cast, so a malformed path is a 404 and not a 500."""
    try:
        uuid.UUID(value)
    except (AttributeError, TypeError, ValueError):
        return False
    return True


def organization_states(*, query: str | None = None, lifecycle_state: str | None = None,
                        limit: int = 50) -> list[dict[str, Any]]:
    """Which organizations exist, and what state each is in."""
    where, params = ["true"], []
    if query:
        where.append("o.name ILIKE %s")
        params.append(f"%{query}%")
    if lifecycle_state:
        where.append("COALESCE(o.lifecycle_state, 'active') = %s")
        params.append(lifecycle_state)
    rows = fetch_all(
        f"""
        SELECT o.org_uid::text AS uid, o.name, o.org_type,
               COALESCE(o.plan_code, o.plan_type) AS plan_code,
               COALESCE(o.lifecycle_state, 'active') AS lifecycle_state,
               COALESCE(o.access_mode, 'full') AS access_mode,
               COALESCE(o.retention_state, 'active') AS retention_state,
               o.seat_limit, o.entitlement_version, o.created_at,
               (SELECT count(*) FROM organization_members m WHERE m.organization_id = o.id
                  AND m.status IN ('active','suspended')) AS members,
               (SELECT s.status FROM billing_subscriptions s WHERE s.organization_id = o.id
                 ORDER BY s.id DESC LIMIT 1) AS billing_status
        FROM organizations o
        WHERE {' AND '.join(where)}
        ORDER BY o.created_at DESC LIMIT %s
        """,
        [*params, min(max(limit, 1), 200)],
    )
    return to_jsonable([dict(r) for r in rows])


def organization_diagnostics(org_uid: str) -> dict[str, Any] | None:
    """The seven state axes for one organization. `None` when there is no such
    organization — the caller turns that into a 404."""
    if not looks_like_uid(org_uid):
        return None
    org = fetch_one(
        """
        SELECT id, org_uid::text AS uid, name, org_type,
               COALESCE(plan_code, plan_type) AS plan_code,
               COALESCE(lifecycle_state, 'active') AS lifecycle_state,
               COALESCE(access_mode, 'full') AS access_mode,
               COALESCE(retention_state, 'active') AS retention_state,
               retention_purge_after, seat_limit, entitlement_version, lifecycle_reason,
               lifecycle_changed_at, created_at
        FROM organizations WHERE org_uid::text = %s
        """,
        [org_uid],
    )
    if org is None:
        return None
    org = dict(org)
    org_id = int(org.pop("id"))

    entitlement = fetch_one(
        "SELECT plan_code, plan_version_id, features, allowances, limits, access_mode, grace_until, "
        "version, updated_at FROM org_entitlements WHERE organization_id = %s", [org_id])
    subscription = fetch_one(
        "SELECT subscription_uid::text AS uid, status, quantity, mode, current_period_end, "
        "cancel_at_period_end, grace_until, (provider_subscription_id IS NOT NULL) AS at_provider "
        "FROM billing_subscriptions WHERE organization_id = %s ORDER BY id DESC LIMIT 1", [org_id])
    contract = fetch_one(
        "SELECT contract_uid::text AS uid, contract_ref, status, seat_limit, end_date "
        "FROM commercial_contracts WHERE organization_id = %s ORDER BY id DESC LIMIT 1", [org_id])
    runs = fetch_all(
        "SELECT run_uid::text AS uid, kind, status, error, created_at, finished_at "
        "FROM provisioning_runs WHERE organization_id = %s ORDER BY created_at DESC LIMIT 5", [org_id])
    grants = fetch_all(
        "SELECT grant_uid::text AS uid, kind, status, expires_at, review_required, reviewed_at "
        "FROM support_grants WHERE organization_id = %s ORDER BY created_at DESC LIMIT 5", [org_id])
    holds = fetch_one(
        "SELECT count(*) FILTER (WHERE status = 'active') AS active, count(*) AS total "
        "FROM legal_holds WHERE organization_id = %s", [org_id])

    return to_jsonable({
        "organization": org,
        "entitlement": dict(entitlement) if entitlement else None,
        "subscription": dict(subscription) if subscription else None,
        "contract": dict(contract) if contract else None,
        "provisioning": [dict(r) for r in runs],
        "support_grants": [dict(r) for r in grants],
        "legal_holds": dict(holds) if holds else {"active": 0, "total": 0},
        "seats": None if org["org_type"] == "individual" else seats.summary(org_id),
    })
