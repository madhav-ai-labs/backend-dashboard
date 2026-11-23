"""Free access, bounded and reversible — and put back when it ends.

    grants.grant(actor, org_uid, plan_code="firm_pro", days=30, reason=…, password=…)
    grants.revoke(actor, uid, reason=…)
    grants.lapse_due(cur)            the maintenance pass

## The entitlement still goes through the one writer

`authz/entitlements.py::apply` is the single writer of `org_entitlements`. It
re-derives the whole entitlement, appends an immutable version row, updates the
mirror columns the engine reads on every request and bumps the authz version —
all in one transaction. This module does not touch any of that. It records the
*decision*, and calls `apply` like everything else does.

## Why the previous plan is written down

An entitlement is **materialised**, not derived on read: the engine reads
`org_entitlements` on every request and must not have to reason about grants. So
when free access ends, something has to put back what was there before — and it
can only do that if that was written down at the time.

That makes this the one expiry in the Command Center that is *not* in the WHERE
clause of every read, and the trade is worth stating. A grant that has run out
but whose maintenance pass has not run leaves a customer with access they are no
longer entitled to: that fails open commercially, and costs money and nothing
else. The alternative — looking a grant up on the authorization path — would put
a commercial table between every request and its answer, and fail in the
direction that locks firms out of their own work.

## Ending a grant does not always restore the old plan

If anything has changed the entitlement since the grant was made, that something
is more current than a decision taken weeks ago. The commonest case is the one
that matters: a customer who buys a paid plan during a complimentary month must
not be silently downgraded when it ends. So the restore is a compare-and-set on
the version the grant itself produced, and a grant that finds the entitlement
has moved on records `superseded` and changes nothing.
"""
from __future__ import annotations

import logging
from typing import Any

from Backend.authz import audit as authz_audit, entitlements, plans
from Backend.authz.principal import Principal
from Backend.db import db_cursor, fetch_all, fetch_one, table_exists
from Backend.governance import sensitive
from Backend.notifications.security import notify_security

log = logging.getLogger(__name__)

#: The ceiling the table's own CHECK enforces. Complimentary access always
#: ends: indefinite free access would have to be renewed by somebody, which is
#: the point of the limit.
MAX_DAYS = 365


class GrantError(Exception):
    def __init__(self, code: str, message: str, *, status: int = 422):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


def available() -> bool:
    return table_exists("complimentary_grants")


def _org(org_uid: str) -> dict[str, Any]:
    row = fetch_one(
        "SELECT id, org_uid::text AS uid, name, org_type, lifecycle_state FROM organizations "
        "WHERE org_uid::text = %s", [org_uid])
    if row is None:
        raise GrantError("not_found", "No such organization.", status=404)
    if row["org_type"] == "platform":
        raise GrantError("invalid", "The platform context has no plan to grant.")
    return row


def live_for(organization_id: int) -> dict[str, Any] | None:
    """The grant currently in force, if any.

    Read with `expires_at > NOW()` as well as the end columns, so a grant whose
    maintenance pass has not run yet is still reported as expired here. The
    entitlement will not have been put back — that needs the pass — but nothing
    reading this is told the grant is live when it is not.
    """
    if not available():
        return None
    return fetch_one(
        """
        SELECT grant_uid::text AS uid, plan_code, previous_plan_code, reason, granted_at,
               expires_at, expires_at > NOW() AS in_force
          FROM complimentary_grants
         WHERE organization_id = %s AND lapsed_at IS NULL AND revoked_at IS NULL
        """,
        [organization_id])


# ---------------------------------------------------------------------------
# Granting
# ---------------------------------------------------------------------------

def grant(actor: Principal, org_uid: str, *, plan_code: str, days: int, reason: str,
          password: str | None = None, totp: str | None = None) -> dict[str, Any]:
    """Put a workspace on a plan it is not paying for, until a date."""
    # Permission first, then the deployment: a 501 naming an unapplied schema
    # file is information about this deployment, and somebody with no permission
    # to act should not be told it.
    sensitive.gate(actor, "platform.grants.manage")
    if not available():
        raise GrantError(
            "not_configured",
            "Complimentary grants need schema/platform_commercial.sql, which is not applied on "
            "this deployment.", status=501)
    org = _org(org_uid)
    if plans.spec(plan_code) is None:
        raise GrantError("invalid", f"'{plan_code}' is not a plan in the catalogue.")
    days = int(days)
    if not 1 <= days <= MAX_DAYS:
        raise GrantError("invalid", f"A complimentary grant runs for 1 to {MAX_DAYS} days.")

    current = entitlements.load(int(org["id"]))
    if current.plan_code == plan_code:
        raise GrantError("conflict", f"That workspace is already on {plan_code}.", status=409)

    payload = {"organization_uid": org["uid"], "plan_code": plan_code, "days": str(days)}
    with sensitive.perform(actor, "platform.grants.manage", action="billing.complimentary_grant",
                           payload=payload, reason=reason,
                           impact=f"{org['name']} gets {plan_code} free for {days} days, then goes "
                                  f"back to {current.plan_code} unless something has changed it by "
                                  "then.",
                           organization_id=int(org["id"]), target_type="organization",
                           target_id=org["uid"], risk="normal",
                           password=password, totp=totp) as cur:
        # The partial unique index allows one live grant per organization, so a
        # second overlapping one is refused by the database rather than by a
        # check that could race.
        cur.execute(
            """
            INSERT INTO complimentary_grants
                (organization_id, plan_code, previous_plan_code, previous_version, reason,
                 granted_by, expires_at)
            VALUES (%s, %s, %s, %s, %s, %s, NOW() + make_interval(days => %s))
            ON CONFLICT DO NOTHING
            RETURNING id, grant_uid::text AS uid, expires_at
            """,
            [org["id"], plan_code, current.plan_code, current.version, reason.strip(),
             actor.user_id, days])
        row = cur.fetchone()
        if row is None:
            raise GrantError(
                "conflict",
                "That workspace already has complimentary access. End that grant before starting "
                "another: two overlapping grants would each think they knew what to restore.",
                status=409)
        applied = entitlements.apply(
            cur, int(org["id"]), plan_code=plan_code, source="platform",
            source_id=int(row["id"]), reason=f"complimentary: {reason.strip()}"[:500],
            actor_id=actor.user_id, if_version=current.version)
        cur.execute("UPDATE complimentary_grants SET granted_version = %s WHERE id = %s",
                    [applied.version, row["id"]])
        notify_security(cur, "plan_changed", organization_id=int(org["id"]), roles=("owner",),
                        actor_name="Madhav.ai")
        authz_audit.change(cur, actor, "PLATFORM_COMPLIMENTARY_GRANTED",
                           organization_id=int(org["id"]), resource_type="organization",
                           resource_id=org["uid"], action="platform.grants.manage", reason=reason,
                           previous={"plan_code": current.plan_code},
                           new={"plan_code": plan_code, "expires_at": str(row["expires_at"]),
                                "grant_uid": row["uid"]})
    return {"uid": row["uid"], "organization_uid": org["uid"], "plan_code": plan_code,
            "previous_plan_code": current.plan_code, "expires_at": row["expires_at"],
            "days": days}


def revoke(actor: Principal, uid: str, *, reason: str, password: str | None = None,
           totp: str | None = None) -> dict[str, Any]:
    """End a grant early and put the previous plan back.

    Same capability as granting: it only ever takes free access away, and the
    person who gave it is the right person to be able to end it.
    """
    # The capability first, before any lookup or any word about this
    # deployment. `perform` below checks it again, which is a dictionary
    # lookup against a cached grant set; without this line a caller with no
    # permission learned whether a uid existed, what an account's status
    # was, or which schema file is unapplied.
    sensitive.gate(actor, "platform.grants.manage")
    if not available():
        raise GrantError("not_configured", "Complimentary grants are not set up on this "
                                           "deployment.", status=501)
    row = fetch_one(
        "SELECT id, organization_id, grant_uid::text AS uid, plan_code, previous_plan_code, "
        "granted_version, lapsed_at, revoked_at FROM complimentary_grants "
        "WHERE grant_uid::text = %s", [uid])
    if row is None:
        raise GrantError("not_found", "No such grant.", status=404)
    if row["lapsed_at"] or row["revoked_at"]:
        raise GrantError("conflict", "That grant has already ended.", status=409)

    with sensitive.perform(actor, "platform.grants.manage", action="billing.complimentary_revoke",
                           payload={"grant_uid": uid, "action": "revoke"}, reason=reason,
                           impact=f"Ends free access and puts {row['previous_plan_code']} back.",
                           organization_id=int(row["organization_id"]), target_type="organization",
                           target_id=uid, password=password, totp=totp) as cur:
        outcome, detail = _restore(cur, row, actor_id=actor.user_id,
                                  why=f"complimentary access revoked: {reason.strip()}"[:500])
        cur.execute(
            "UPDATE complimentary_grants SET revoked_at = NOW(), revoked_by = %s, "
            "revoke_reason = %s, outcome = %s, outcome_detail = NULLIF(%s, '') "
            "WHERE id = %s AND lapsed_at IS NULL AND revoked_at IS NULL RETURNING id",
            [actor.user_id, reason.strip(), outcome, detail or "", row["id"]])
        if cur.fetchone() is None:
            raise GrantError("conflict", "That grant ended while this was being decided.",
                             status=409)
        if outcome == "restored":
            notify_security(cur, "plan_changed", organization_id=int(row["organization_id"]),
                            roles=("owner",), actor_name="Madhav.ai")
        authz_audit.change(cur, actor, "PLATFORM_COMPLIMENTARY_REVOKED",
                           organization_id=int(row["organization_id"]),
                           resource_type="organization", resource_id=uid,
                           action="platform.grants.manage", reason=reason,
                           new={"outcome": outcome, "detail": detail})
    return {"uid": uid, "outcome": outcome, "detail": detail,
            "restored_plan_code": row["previous_plan_code"] if outcome == "restored" else None}


def _restore(cur, row: dict[str, Any], *, actor_id: int | None, why: str) -> tuple[str, str | None]:
    """Put the previous plan back, unless something else has moved on.

    Returns the outcome and a sentence for it. `superseded` is not a failure: it
    is the correct answer when the entitlement has changed since the grant,
    because whatever changed it is more current than this decision.
    """
    organization_id = int(row["organization_id"])
    previous = row["previous_plan_code"]
    if not previous:
        return "superseded", "There was no previous plan recorded to go back to."
    try:
        entitlements.apply(cur, organization_id, plan_code=previous, source="platform",
                           source_id=int(row["id"]), reason=why, actor_id=actor_id,
                           if_version=row["granted_version"])
    except entitlements.ConcurrentEntitlementChange:
        return ("superseded",
                "The entitlement has changed since the grant was made, so it was left alone "
                "rather than rolled back to an older plan.")
    except Exception as exc:  # noqa: BLE001 - recorded, not swallowed
        log.warning("grant %s: restore failed: %s", row["uid"], exc)
        return "failed", f"The previous plan could not be restored ({type(exc).__name__})."
    return "restored", None


# ---------------------------------------------------------------------------
# Housekeeping
# ---------------------------------------------------------------------------

def lapse_due(cur) -> dict[str, Any]:
    """End every grant whose date has passed, and put the previous plans back.

    The one piece of housekeeping in the Command Center that genuinely has to
    run for a rule to take effect, for the reason in the module docstring. It is
    written so that running it twice is harmless and running it late is the only
    cost: each grant is claimed by a compare-and-set, and the restore is itself
    a compare-and-set on the entitlement version.
    """
    if not available():
        return {"skipped": "not_installed"}
    cur.execute(
        """
        SELECT id, organization_id, grant_uid::text AS uid, plan_code, previous_plan_code,
               granted_version
          FROM complimentary_grants
         WHERE lapsed_at IS NULL AND revoked_at IS NULL AND expires_at <= NOW()
         ORDER BY expires_at
         LIMIT 200
        """)
    due = [dict(row) for row in cur.fetchall()]
    counts = {"lapsed": 0, "restored": 0, "superseded": 0, "failed": 0}
    for row in due:
        outcome, detail = _restore(cur, row, actor_id=None,
                                   why="complimentary access expired")
        cur.execute(
            "UPDATE complimentary_grants SET lapsed_at = NOW(), outcome = %s, "
            "outcome_detail = NULLIF(%s, '') WHERE id = %s AND lapsed_at IS NULL "
            "AND revoked_at IS NULL RETURNING id",
            [outcome, detail or "", row["id"]])
        if cur.fetchone() is None:
            continue
        counts["lapsed"] += 1
        counts[outcome] = counts.get(outcome, 0) + 1
        if outcome == "restored":
            notify_security(cur, "plan_changed", organization_id=int(row["organization_id"]),
                            roles=("owner",), actor_name="Madhav.ai")
        authz_audit.change(cur, None, "PLATFORM_COMPLIMENTARY_LAPSED",
                           organization_id=int(row["organization_id"]),
                           resource_type="organization", resource_id=row["uid"],
                           action="platform.grants.manage",
                           new={"outcome": outcome, "detail": detail})
    return counts


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------

def listing(*, live_only: bool = False, organization_uid: str | None = None,
            limit: int = 50) -> list[dict[str, Any]]:
    if not available():
        return []
    return fetch_all(
        """
        SELECT g.grant_uid::text AS uid, g.plan_code, g.previous_plan_code, g.reason,
               g.granted_at, g.expires_at, g.lapsed_at, g.revoked_at, g.revoke_reason,
               g.outcome, g.outcome_detail,
               g.lapsed_at IS NULL AND g.revoked_at IS NULL AND g.expires_at > NOW() AS in_force,
               o.name AS organization, o.org_uid::text AS organization_uid,
               gb.email AS granted_by, rb.email AS revoked_by
          FROM complimentary_grants g
          JOIN organizations o ON o.id = g.organization_id
          LEFT JOIN app_users gb ON gb.id = g.granted_by
          LEFT JOIN app_users rb ON rb.id = g.revoked_by
         WHERE (NOT %s OR (g.lapsed_at IS NULL AND g.revoked_at IS NULL))
           AND (%s::text IS NULL OR o.org_uid::text = %s)
         ORDER BY g.granted_at DESC
         LIMIT %s
        """,
        [live_only, organization_uid, organization_uid, max(1, min(limit, 200))])


def overdue() -> list[dict[str, Any]]:
    """Grants whose date has passed and whose plan has not been put back yet.

    Worth showing, because it is the measure of whether the maintenance pass is
    running — and the only state in which a customer has access they are no
    longer entitled to.
    """
    if not available():
        return []
    return fetch_all(
        """
        SELECT g.grant_uid::text AS uid, g.plan_code, g.previous_plan_code, g.expires_at,
               o.name AS organization, o.org_uid::text AS organization_uid
          FROM complimentary_grants g JOIN organizations o ON o.id = g.organization_id
         WHERE g.lapsed_at IS NULL AND g.revoked_at IS NULL AND g.expires_at <= NOW()
         ORDER BY g.expires_at
         LIMIT 100
        """)
