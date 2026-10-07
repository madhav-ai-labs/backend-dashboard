"""Entitlements: what a customer has been contracted to use.

    of(context)                     -> Entitlement          (cached, hot path)
    derive(...)                     -> dict                 (pure; testable with no provider)
    apply(cur, org, ...)            -> Entitlement          (the ONLY writer)
    require_allowance(name)         -> None | AccessDenied
    limit(name)                     -> int | None
    require_within(key, used)       -> None | LimitReached

**Entitlement is not authorization.** Authorization asks whether this person may
do this to this resource; entitlement asks what this customer purchased. Both
must hold, and they are kept apart on purpose:

    plan catalogue → subscription / contract → ENTITLEMENT → authorization

`org_entitlements` is the one table the engine reads from the commercial layer,
and `apply()` below is its only writer. Billing code never writes it: it calls
`apply()`, which re-derives the document and writes the mirror columns and the
version bump in the caller's transaction. One function, one direction.

**The policy, from the spec:** an expired contract or a reduced entitlement
blocks NEW usage and never touches existing work. That is `access_mode`:

    full       everything the plan allows
    read_only  reading, downloading and exporting continue; new work is refused
    frozen     as read_only, and administration is reduced to export and audit

Neither read_only nor frozen changes the feature set — reducing features is a
plan change. Keeping those two separate is what stops a billing problem from
looking like a permission change.
"""
from __future__ import annotations

import json
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from Backend.authz import clock, plans, registry
from Backend.db import fetch_one

#: What a context with no entitlement row gets: everything, unlimited. Contexts
#: that predate the commercial layer resolve here until the backfill names them
#: explicitly, so introducing entitlements takes nothing away from anyone.
GRANDFATHER_CODE = "legacy"


@dataclass(frozen=True)
class Entitlement:
    organization_id: int
    plan_code: str
    plan_version_id: int | None
    features: frozenset[str]
    allowances: frozenset[str]
    limits: dict[str, int | None]
    access_mode: str
    grace_until: datetime | None
    version: int
    source: str = "default"

    def has_feature(self, feature: str | None) -> bool:
        return feature is None or feature in self.features

    def has_allowance(self, allowance: str) -> bool:
        return allowance in self.allowances

    def limit(self, key: str) -> int | None:
        return self.limits.get(key)

    def as_dict(self) -> dict[str, Any]:
        return {
            "plan_code": self.plan_code, "plan_version_id": self.plan_version_id,
            "features": sorted(self.features), "allowances": sorted(self.allowances),
            "limits": dict(self.limits), "access_mode": self.access_mode,
            "grace_until": self.grace_until.isoformat() if self.grace_until else None,
            "version": self.version, "source": self.source,
        }


def _grandfather(org_id: int) -> Entitlement:
    plan = plans.spec(GRANDFATHER_CODE)
    doc = plans.document(plan)
    return Entitlement(org_id, GRANDFATHER_CODE, None, frozenset(doc["features"]),
                       frozenset(doc["allowances"]), dict(doc["limits"]), "full", None, 0, "default")


# ---------------------------------------------------------------------------
# Reading — cached against the version mirrored on `organizations`
# ---------------------------------------------------------------------------

_cache: dict[tuple[int, int], Entitlement] = {}
_lock = threading.Lock()


def of(context) -> Entitlement:
    """This context's entitlement.

    The context row is already read once per request, and carries
    `entitlement_version`, so a hit here costs nothing and a change is visible
    on the very next request. Version 0 means no row yet: the grandfather.
    """
    org_id = int(context.id)
    version = int(getattr(context, "entitlement_version", 0) or 0)
    if version == 0:
        return _grandfather(org_id)
    key = (org_id, version)
    with _lock:
        hit = _cache.get(key)
    if hit is not None:
        return hit
    loaded = load(org_id)
    with _lock:
        _cache[(org_id, loaded.version)] = loaded
        if len(_cache) > 4096:                      # a dev box opens far fewer contexts than this
            _cache.clear()
            _cache[(org_id, loaded.version)] = loaded
    return loaded


def load(org_id: int) -> Entitlement:
    """Read the entitlement straight from the database, bypassing the cache."""
    row = fetch_one(
        """
        SELECT organization_id, plan_code, plan_version_id, features, allowances, limits,
               access_mode, grace_until, version, source
        FROM org_entitlements WHERE organization_id = %s
        """,
        [org_id],
    )
    if not row:
        return _grandfather(org_id)
    return Entitlement(
        int(row["organization_id"]), row["plan_code"], row.get("plan_version_id"),
        frozenset(row.get("features") or ()), frozenset(row.get("allowances") or ()),
        dict(row.get("limits") or {}), row.get("access_mode") or "full", row.get("grace_until"),
        int(row.get("version") or 1), row.get("source") or "default",
    )


def clear_cache() -> None:
    with _lock:
        _cache.clear()


def features_for(plan_code: str | None) -> frozenset[str]:
    """The features a plan includes, for `registry.entitled`'s plan-only view.

    Used where no organization is in hand. A plan code that is not in the
    catalogue resolves to the grandfather rather than to nothing: an unknown
    code is a data problem, and refusing every feature would take a working
    workspace away over one.
    """
    plan = plans.spec(plan_code) or plans.spec(GRANDFATHER_CODE)
    return frozenset(plan.features)


# ---------------------------------------------------------------------------
# Deriving — a pure function, so the whole mapping is testable with no provider
# ---------------------------------------------------------------------------

#: Statuses that mean the customer is paid up and working normally.
LIVE_STATUSES = frozenset({"active", "renewal_due"})
#: Statuses that keep working only while a grace window is open.
GRACE_STATUSES = frozenset({"past_due"})
#: Statuses that restrict new work but never touch existing work.
RESTRICTED_STATUSES = frozenset({"grace_period", "suspended", "expired"})
#: The end of the commercial relationship: new work stops, data is preserved,
#: export stays available. Deletion is a separate lifecycle (retention).
FROZEN_STATUSES = frozenset({"terminated"})


def derive(document: dict[str, Any], *, billing_status: str | None, now: datetime | None = None,
           grace_until: datetime | None = None, period_end: datetime | None = None,
           cancel_at_period_end: bool = False, seats: int | None = None) -> dict[str, Any]:
    """The entitlement a plan document plus a billing state comes to.

    Pure: no database, no provider, no clock of its own unless asked. Every
    rule the spec states about expiry and reduction lives here, so it can be
    tested as a table rather than through a payment flow.
    """
    now = now or clock.now()
    doc = plans.validate_document(document)
    limits = dict(doc["limits"])
    if doc.get("per_seat") and seats is not None:
        # A per-seat plan's seat limit is what the customer actually bought.
        limits["seats"] = int(seats)

    access = "full"
    status = billing_status or "active"
    if status in FROZEN_STATUSES:
        access = "frozen"
    elif status in RESTRICTED_STATUSES:
        access = "read_only"
    elif status in GRACE_STATUSES:
        access = "full" if (grace_until and grace_until > now) else "read_only"
    elif status == "cancelled":
        # Cancelled but paid to the end of the period: nothing changes until then.
        access = "full" if (period_end and period_end > now) else "read_only"
    elif status in ("draft", "pending_payment"):
        # Nothing has been paid for yet. An existing workspace keeps reading its
        # own work; a brand-new one is still in provisioning and not usable at all.
        access = "read_only"
    elif status in LIVE_STATUSES:
        access = "full"
        if cancel_at_period_end:
            access = "full"             # still paid; the end date does the work later
    return {
        "features": doc["features"],
        "allowances": doc["allowances"],
        "limits": limits,
        "access_mode": access,
        "grace_until": grace_until,
    }


# ---------------------------------------------------------------------------
# Writing — the only path from the commercial layer into authorization
# ---------------------------------------------------------------------------

def apply(cur, organization_id: int, *, plan_code: str, plan_version_id: int | None = None,
          source: str, source_id: int | None = None, reason: str = "", actor_id: int | None = None,
          document: dict[str, Any] | None = None, billing_status: str | None = None,
          grace_until: datetime | None = None, period_end: datetime | None = None,
          cancel_at_period_end: bool = False, seats: int | None = None,
          if_version: int | None = None) -> Entitlement:
    """Re-derive and store this organization's entitlement, in the caller's transaction.

    Writes `org_entitlements`, appends an immutable `org_entitlement_versions`
    row, updates the mirror columns on `organizations` and bumps the authz
    version — so the change is visible on the organization's very next request
    and is explainable afterwards.

    `if_version` makes the write a compare-and-set: pass the version you read
    and a concurrent change fails instead of overwriting silently.
    """
    from Backend.authz.principal import bump_versions

    plan = plans.spec(plan_code)
    if plan is None and document is None:
        raise plans.PlanError(f"Unknown plan '{plan_code}'.")
    doc = document if document is not None else plans.document(plan, seats=seats)
    derived = derive(doc, billing_status=billing_status, grace_until=grace_until, period_end=period_end,
                     cancel_at_period_end=cancel_at_period_end, seats=seats)

    cur.execute("SELECT version FROM org_entitlements WHERE organization_id = %s FOR UPDATE", [organization_id])
    row = cur.fetchone()
    current_version = int(row["version"]) if row else 0
    if if_version is not None and current_version != if_version:
        raise ConcurrentEntitlementChange(
            f"The entitlement moved to version {current_version} while this change was being prepared.")
    version = current_version + 1

    cur.execute(
        """
        INSERT INTO org_entitlements (organization_id, plan_code, plan_version_id, source, source_id,
                                      features, allowances, limits, access_mode, grace_until, version,
                                      updated_at, updated_by)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s, %s, %s, NOW(), %s)
        ON CONFLICT (organization_id) DO UPDATE
            SET plan_code = EXCLUDED.plan_code, plan_version_id = EXCLUDED.plan_version_id,
                source = EXCLUDED.source, source_id = EXCLUDED.source_id,
                features = EXCLUDED.features, allowances = EXCLUDED.allowances,
                limits = EXCLUDED.limits, access_mode = EXCLUDED.access_mode,
                grace_until = EXCLUDED.grace_until, version = EXCLUDED.version,
                updated_at = NOW(), updated_by = EXCLUDED.updated_by
        """,
        [organization_id, plan_code, plan_version_id, source, source_id,
         derived["features"], derived["allowances"], json.dumps(derived["limits"]),
         derived["access_mode"], derived["grace_until"], version, actor_id],
    )
    cur.execute(
        """
        INSERT INTO org_entitlement_versions (organization_id, version, plan_code, plan_version_id, document,
                                              access_mode, source, source_id, reason, actor_id)
        VALUES (%s, %s, %s, %s, %s::jsonb, %s, %s, %s, %s, %s)
        """,
        [organization_id, version, plan_code, plan_version_id,
         json.dumps({k: v for k, v in derived.items() if k != "grace_until"}),
         derived["access_mode"], source, source_id, reason, actor_id],
    )
    # The mirror the engine reads on every request, written in this same
    # transaction so it can never disagree with the row above.
    cur.execute(
        """
        UPDATE organizations
           SET plan_code = %s, access_mode = %s, seat_limit = %s, entitlement_version = %s
         WHERE id = %s
        """,
        [plan_code, derived["access_mode"], derived["limits"].get("seats"), version, organization_id],
    )
    bump_versions(cur, f"org:{organization_id}")
    clear_cache()
    return Entitlement(organization_id, plan_code, plan_version_id, frozenset(derived["features"]),
                       frozenset(derived["allowances"]), dict(derived["limits"]), derived["access_mode"],
                       derived["grace_until"], version, source)


class ConcurrentEntitlementChange(RuntimeError):
    """Another change landed first. Re-read and decide again."""


# ---------------------------------------------------------------------------
# Enforcement helpers for the feature paths
# ---------------------------------------------------------------------------

def allowed_allowance(allowance: str, who=None) -> bool:
    from Backend.authz.principal import current_principal

    p = who or current_principal()
    if p.kind == "service":
        return True                      # platform corpus work has no plan to weigh
    if p.context is None:
        return False
    return of(p.context).has_allowance(allowance)


def require_allowance(allowance: str, who=None) -> None:
    """Refuse a path this context's plan does not include.

    A capability refusal, not a resource one: the caller is told plainly that
    their plan does not include it, because pretending the feature does not
    exist would be a worse answer than naming the limit.
    """
    from Backend.authz.engine import Decision
    from Backend.authz.guard import AccessDenied
    from Backend.authz.principal import current_principal

    if allowance not in registry.ALLOWANCES:
        raise ValueError(f"Unknown allowance '{allowance}'")
    p = who or current_principal()
    if not allowed_allowance(allowance, p):
        decision = Decision(False, allowance, "ENTITLEMENT_MISSING", None, None)
        from Backend.authz import audit as authz_audit

        authz_audit.decision(p, decision)
        raise AccessDenied(decision, not_found=False)


def limit(key: str, who=None) -> int | None:
    from Backend.authz.principal import current_principal

    p = who or current_principal()
    if p.context is None:
        return 0
    return of(p.context).limit(key)


class LimitReached(Exception):
    """The plan's number for something has been reached.

    Not a permission refusal, and answered differently on purpose: the caller
    may do this, the workspace has simply used what its plan includes. So the
    answer names the limit and what was counted, which is what lets a person
    decide whether to free one up or change plan.
    """

    code = "plan_limit"
    status = 409

    def __init__(self, key: str, limit: int, used: int, message: str):
        super().__init__(message)
        self.key = key
        self.limit = limit
        self.used = used
        self.message = message


def require_within(key: str, used: int, *, message: str, who=None) -> None:
    """Refuse to add one more of something the plan counts.

    `used` is how many exist now. A limit only ever stops the *next* one: a
    workspace already over a limit that was lowered keeps everything it has
    and cannot add until it is back under. `None` means unlimited.
    `message` is a format string given `limit` and `used`.
    """
    from Backend.authz.principal import current_principal

    if key not in plans.LIMIT_KEYS:
        raise ValueError(f"Unknown limit '{key}'")
    p = who or current_principal()
    if p.kind == "service" or p.context is None:
        return
    allowed = of(p.context).limit(key)
    if allowed is None or int(used) < int(allowed):
        return
    from Backend.authz import audit as authz_audit
    from Backend.authz.engine import Decision

    authz_audit.decision(p, Decision(False, f"limit.{key}", "ENTITLEMENT_LIMIT", None, None))
    raise LimitReached(key, int(allowed), int(used), message.format(limit=int(allowed), used=int(used)))


def utc(value: datetime | None) -> datetime | None:
    return value.astimezone(timezone.utc) if value is not None else None
