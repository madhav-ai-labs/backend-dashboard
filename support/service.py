"""Support and break-glass access.

    request(actor, ...)            -> a grant awaiting a second admin
    approve(actor, uid, ...)       -> active, time-limited, least-privilege
    reject / revoke / review       -> the rest of the lifecycle
    principal_for(actor, org_uid)  -> the principal a support route acts with
    record(grant, ...)             -> what was reached under a grant

Three design decisions worth stating plainly, because they are what make this
an emergency mechanism rather than a backdoor:

**There is no support context switch.** Staff never enter a customer tenant
through `resolve_context`; every support route names the organization
explicitly and builds a principal from a live grant. That removes the whole
class of "staff were accidentally working inside a customer's workspace", and
`authz/principal.resolve_context` is untouched.

**Scope is never content.** The engine refuses every resource action for a
support principal, unconditionally (`SUPPORT_SCOPE`). A `support` grant yields
diagnostics; `break_glass` adds administration so a locked-out customer can be
helped. Neither can read a matter, a document or a draft, and neither crosses
an ethical wall.

**Expiry is enforced on read.** A grant is usable only while
`status = 'active' AND expires_at > NOW()`, so a failed sweeper cannot extend
anyone's access, and an open session cannot outlive the grant behind it.

Step-up re-authentication is required to request and to approve: the password
(or a TOTP code) is checked again at that moment, so a borrowed session is not
enough to reach customer data.
"""
from __future__ import annotations

import logging
from datetime import timedelta
from typing import Any

from Backend.authz import audit as authz_audit, clock, contexts, settings as platform_settings
from Backend.authz.guard import require_capability
from Backend.authz.principal import Principal, support_principal
from Backend.db import db_cursor, fetch_all, fetch_one, to_jsonable

log = logging.getLogger("madhav.support")

#: What each kind of grant may hold. Deliberately no content verbs anywhere:
#: the engine refuses those for a support principal regardless of this list.
CAPABILITIES_BY_KIND: dict[str, frozenset[str]] = {
    # Diagnose: who can see what, what the audit trail says, who the members
    # are, what the jobs did. Enough to answer "why can't my colleague open
    # this?" without reading the thing itself.
    "support": frozenset({"access.review", "audit.view", "member.view", "ops.view"}),
    # Un-break: a customer locked out by their own configuration (a wall, a
    # role, a policy) needs someone able to change it.
    "break_glass": frozenset({"access.review", "audit.view", "member.view", "ops.view",
                              "member.manage", "role.manage", "policy.manage", "org.manage"}),
    "emergency": frozenset({"access.review", "audit.view", "member.view", "ops.view",
                            "member.manage", "role.manage", "policy.manage", "org.manage"}),
}

#: Ceilings, in minutes. Configurable as platform settings; these are the
#: defaults. The emergency path is deliberately the shortest.
DEFAULT_MINUTES = {"support": 120, "break_glass": 60, "emergency": 15}
MAX_MINUTES = {"support": 8 * 60, "break_glass": 4 * 60, "emergency": 30}


class SupportError(Exception):
    def __init__(self, code: str, message: str, *, status: int = 400):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


def _minutes(kind: str, requested: int | None) -> int:
    ceiling = platform_settings.get_int(f"support.max_minutes.{kind}", MAX_MINUTES[kind])
    default = platform_settings.get_int(f"support.default_minutes.{kind}", DEFAULT_MINUTES[kind])
    value = int(requested or default)
    if value < 1:
        raise SupportError("invalid", "Access has to last at least a minute.", status=422)
    return min(value, ceiling)


def step_up(actor: Principal, *, password: str | None, totp: str | None) -> None:
    """Re-authenticate the human behind the session, right now.

    A support request and an approval both go through this: a session someone
    walked away from, or one lifted from a laptop, is not enough to reach a
    customer's workspace.

    The checking itself lives in `security/stepup.py` now, because the Command
    Center's sensitive actions need the same thing and two copies of "re-prove
    who you are" is one copy too many. What stays here is the wording and the
    error codes, which are support's own: the frontend tells
    `step_up_required` apart from `step_up_failed` to decide whether to ask
    again or to say the code was wrong.

    Deliberately *not* using `stepup.require`: that records a single-use proof
    bound to a capability, and support access already has its own record — the
    grant, with its reason, scope and expiry. Recording a second artefact for
    the same act would make the access log read as two events.
    """
    from Backend.security import stepup

    try:
        stepup.verify_credentials(actor, password=password, totp=totp)
    except stepup.StepUpRequired as exc:
        if exc.code == "step_up_failed":
            raise SupportError("step_up_failed", "That code is not right.", status=403) from exc
        if "Set a password" in exc.message:
            raise SupportError("step_up_required",
                               "Set a password before using support access.", status=403) from exc
        raise SupportError("step_up_required",
                           "Confirm your password (or your authenticator code) to use support access.",
                           status=403) from exc


# ---------------------------------------------------------------------------
# The lifecycle
# ---------------------------------------------------------------------------

def request(actor: Principal, *, organization_uid: str, kind: str = "support", reason: str,
            minutes: int | None = None, matter_uid: str | None = None, incident_ref: str | None = None,
            write: bool = False, export: bool = False, password: str | None = None,
            totp: str | None = None) -> dict[str, Any]:
    """Ask for scoped access to one customer workspace."""
    require_capability("platform.support.request", who=actor)
    if kind not in CAPABILITIES_BY_KIND:
        raise SupportError("invalid", "Unknown kind of support access.", status=422)
    reason = (reason or "").strip()
    if len(reason) < 20:
        raise SupportError("invalid", "Describe the incident in at least 20 characters.", status=422)
    if kind == "emergency" and not (incident_ref or "").strip():
        raise SupportError("invalid", "An emergency override needs an incident reference.", status=422)
    step_up(actor, password=password, totp=totp)

    org = contexts.context_by_uid(organization_uid)
    if org is None:
        raise SupportError("not_found", "No such organization.", status=404)
    matter_id = None
    if matter_uid:
        row = fetch_one("SELECT id FROM workspace_matters WHERE matter_uid::text = %s AND organization_id = %s",
                        [matter_uid, org["id"]])
        if row is None:
            raise SupportError("not_found", "No such matter in that organization.", status=404)
        matter_id = int(row["id"])

    granted = sorted(CAPABILITIES_BY_KIND[kind])
    expires = clock.now() + timedelta(minutes=_minutes(kind, minutes))
    # An emergency grant is active immediately — that is its whole purpose —
    # and is flagged for a review a different admin must clear.
    immediate = kind == "emergency"
    with db_cursor(commit=True) as cur:
        try:
            cur.execute(
                """
                INSERT INTO support_grants (kind, status, organization_id, matter_id, requested_by, reason,
                                            incident_ref, requested_capabilities, granted_capabilities,
                                            write_requested, export_requested, expires_at, activated_at,
                                            review_required)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                RETURNING id, grant_uid::text AS uid, status, expires_at
                """,
                [kind, "active" if immediate else "requested", org["id"], matter_id, actor.user_id, reason,
                 (incident_ref or "").strip() or None, granted, granted if immediate else [],
                 bool(write), bool(export), expires, clock.now() if immediate else None, immediate],
            )
        except Exception as exc:
            if "support_grants_active_idx" in str(exc):
                raise SupportError("conflict", "You already have a live request for this organization.",
                                   status=409) from None
            raise
        row = dict(cur.fetchone())
        _event(cur, int(row["id"]), "SUPPORT_REQUESTED", actor=actor,
               detail=f"{kind} for {minutes or 'default'} minutes")
        _audit(cur, actor, "SUPPORT_ACCESS_REQUESTED" if not immediate else "SUPPORT_EMERGENCY_ACTIVATED",
               org_id=int(org["id"]), grant_uid=row["uid"], reason=reason,
               new={"kind": kind, "expires_at": expires.isoformat(), "write": bool(write),
                    "export": bool(export), "incident_ref": incident_ref})
        if immediate:
            _notify_owners(cur, int(org["id"]), kind)
    if immediate:
        log.warning("EMERGENCY support access activated for organization %s by user %s (incident %s)",
                    org["id"], actor.user_id, incident_ref)
    return to_jsonable({**row, "kind": kind, "organization_uid": organization_uid,
                        "needs_approval": not immediate})


def approve(actor: Principal, grant_uid: str, *, capabilities: list[str] | None = None,
            write: bool = False, export: bool = False, minutes: int | None = None,
            password: str | None = None, totp: str | None = None) -> dict[str, Any]:
    """A second platform admin approves — never the requester.

    The no-self-approval rule is enforced in SQL as well as here: the UPDATE
    carries `requested_by <> approver`, and the table has a CHECK constraint, so
    neither a second session nor a bug in this function can get around it.
    """
    require_capability("platform.support.approve", who=actor)
    step_up(actor, password=password, totp=totp)
    grant = _grant(grant_uid)
    if grant["status"] != "requested":
        raise SupportError("conflict", f"That request is {grant['status']}.", status=409)
    if int(grant["requested_by"]) == int(actor.user_id):
        raise SupportError("forbidden", "Support access needs a second person to approve it.", status=403)

    allowed = CAPABILITIES_BY_KIND[grant["kind"]]
    chosen = sorted(set(capabilities or grant["requested_capabilities"] or []) & allowed) or sorted(allowed)
    expires = clock.now() + timedelta(minutes=_minutes(grant["kind"], minutes))
    with db_cursor(commit=True) as cur:
        cur.execute(
            """
            UPDATE support_grants
               SET status = 'active', approved_by = %s, approved_at = NOW(), activated_at = NOW(),
                   granted_capabilities = %s, write_requested = %s, export_requested = %s, expires_at = %s
             WHERE id = %s AND status = 'requested' AND requested_by <> %s
            RETURNING grant_uid::text AS uid, status, expires_at, granted_capabilities
            """,
            [actor.user_id, chosen, bool(write and grant["write_requested"]),
             bool(export and grant["export_requested"]), expires, grant["id"], actor.user_id],
        )
        row = cur.fetchone()
        if row is None:
            # The SQL refused it: either someone else moved it, or this is the
            # requester trying to approve their own request.
            raise SupportError("forbidden", "That request cannot be approved by you.", status=403)
        row = dict(row)
        _event(cur, int(grant["id"]), "SUPPORT_APPROVED", actor=actor,
               detail=f"capabilities: {', '.join(chosen)}")
        _audit(cur, actor, "SUPPORT_ACCESS_APPROVED", org_id=int(grant["organization_id"]),
               grant_uid=grant_uid, reason=grant["reason"],
               new={"granted": chosen, "expires_at": expires.isoformat(),
                    "write": bool(write), "export": bool(export)})
        _notify_owners(cur, int(grant["organization_id"]), grant["kind"])
    return to_jsonable(row)


def reject(actor: Principal, grant_uid: str, *, reason: str | None = None) -> dict[str, Any]:
    require_capability("platform.support.approve", who=actor)
    grant = _grant(grant_uid)
    with db_cursor(commit=True) as cur:
        cur.execute("UPDATE support_grants SET status = 'rejected', revoked_at = NOW(), revoked_by = %s "
                    "WHERE id = %s AND status = 'requested' RETURNING grant_uid::text AS uid",
                    [actor.user_id, grant["id"]])
        if cur.fetchone() is None:
            raise SupportError("conflict", f"That request is {grant['status']}.", status=409)
        _event(cur, int(grant["id"]), "SUPPORT_REJECTED", actor=actor, detail=reason or "")
        _audit(cur, actor, "SUPPORT_ACCESS_REJECTED", org_id=int(grant["organization_id"]),
               grant_uid=grant_uid, reason=reason)
    return {"uid": grant_uid, "status": "rejected"}


def revoke(actor: Principal, grant_uid: str, *, reason: str | None = None) -> dict[str, Any]:
    """End access now. Takes effect immediately, including for an open session,
    because every support request re-reads the grant."""
    require_capability("platform.support.approve", who=actor)
    grant = _grant(grant_uid)
    with db_cursor(commit=True) as cur:
        cur.execute("UPDATE support_grants SET status = 'revoked', revoked_at = NOW(), revoked_by = %s "
                    "WHERE id = %s AND status IN ('requested', 'approved', 'active') "
                    "RETURNING grant_uid::text AS uid", [actor.user_id, grant["id"]])
        if cur.fetchone() is None:
            raise SupportError("conflict", f"That grant is {grant['status']}.", status=409)
        _event(cur, int(grant["id"]), "SUPPORT_REVOKED", actor=actor, detail=reason or "")
        _audit(cur, actor, "SUPPORT_ACCESS_REVOKED", org_id=int(grant["organization_id"]),
               grant_uid=grant_uid, reason=reason)
    return {"uid": grant_uid, "status": "revoked"}


def review(actor: Principal, grant_uid: str, *, note: str) -> dict[str, Any]:
    """Clear the mandatory post-incident review on an emergency override.

    Not by the person who used it: an emergency that reviews itself is not
    reviewed.
    """
    require_capability("platform.support.approve", who=actor)
    grant = _grant(grant_uid)
    if not grant["review_required"]:
        raise SupportError("invalid", "That grant does not need a review.", status=422)
    if int(grant["requested_by"]) == int(actor.user_id):
        raise SupportError("forbidden", "An emergency override has to be reviewed by someone else.", status=403)
    if len((note or "").strip()) < 20:
        raise SupportError("invalid", "A review needs at least 20 characters.", status=422)
    with db_cursor(commit=True) as cur:
        cur.execute("UPDATE support_grants SET reviewed_by = %s, reviewed_at = NOW(), review_note = %s, "
                    "review_required = false WHERE id = %s RETURNING grant_uid::text AS uid",
                    [actor.user_id, note.strip(), grant["id"]])
        cur.fetchone()
        _event(cur, int(grant["id"]), "SUPPORT_REVIEWED", actor=actor, detail=note.strip()[:500])
        _audit(cur, actor, "SUPPORT_ACCESS_REVIEWED", org_id=int(grant["organization_id"]),
               grant_uid=grant_uid, reason=note.strip()[:500])
    return {"uid": grant_uid, "reviewed": True}


def expire_due(cur) -> int:
    """Mark grants whose time has passed. Hygiene only — expiry is enforced on
    read, so this running late never extends anyone's access."""
    cur.execute("UPDATE support_grants SET status = 'expired' "
                "WHERE status IN ('requested', 'approved', 'active') AND expires_at <= NOW() "
                "RETURNING id")
    rows = cur.fetchall()
    for row in rows:
        _event(cur, int(row["id"]), "SUPPORT_EXPIRED", actor=None, detail="the grant's time ran out")
    return len(rows)


# ---------------------------------------------------------------------------
# Using a grant
# ---------------------------------------------------------------------------

def live_grant(staff_user_id: int, organization_id: int) -> dict[str, Any] | None:
    """This staff member's usable grant for this organization, or None.

    The expiry is in the WHERE clause: nothing anywhere else has to remember to
    check it, and a sweeper that never runs cannot extend access.
    """
    return fetch_one(
        """
        SELECT id, grant_uid::text AS uid, kind, organization_id, matter_id, granted_capabilities,
               write_requested, export_requested, expires_at, reason, incident_ref
        FROM support_grants
        WHERE requested_by = %s AND organization_id = %s AND status = 'active' AND expires_at > NOW()
        ORDER BY id DESC LIMIT 1
        """,
        [staff_user_id, organization_id],
    )


def principal_for(actor: Principal, organization_uid: str) -> tuple[Principal, dict[str, Any]]:
    """The principal a support route acts with, built from a live grant.

    Note what this is *not*: a context switch. The staff member's own context is
    untouched, and this principal exists only for the duration of one request
    against one named organization.
    """
    org = contexts.context_by_uid(organization_uid)
    if org is None:
        raise SupportError("not_found", "Not found.", status=404)
    grant = live_grant(int(actor.user_id), int(org["id"]))
    if grant is None:
        # The same answer as "no such organization": whether Madhav.ai has a
        # customer by that id is not something an unapproved request learns.
        raise SupportError("not_found", "Not found.", status=404)
    principal = support_principal(int(actor.user_id), org, grant)
    return principal, grant


def record(grant: dict[str, Any], *, event: str, action: str | None = None, resource_type: str | None = None,
           resource_id: str | None = None, detail: str | None = None, actor: Principal | None = None) -> None:
    """Record one use of a grant — in its own log and in both audit chains.

    Both chains on purpose: the platform's, because this is a staff action, and
    the customer's, because it happened to them and they are entitled to see
    that it did.
    """
    with db_cursor(commit=True) as cur:
        _event(cur, int(grant["id"]), event, actor=actor, action=action, resource_type=resource_type,
               resource_id=resource_id, detail=detail)
        _audit(cur, actor, event, org_id=int(grant["organization_id"]), grant_uid=grant["uid"],
               reason=detail, new={"action": action, "resource_type": resource_type})


def diagnostics(principal: Principal, grant: dict[str, Any]) -> dict[str, Any]:
    """The composed state of one customer workspace.

    Counts and states only: how many matters, not what they are called. A
    support engineer answering "why can this firm not invite anyone?" needs the
    seat numbers and the access mode, never a client's name.
    """
    from Backend.authz import entitlements, seats

    context = principal.context
    ent = entitlements.of(context)
    counts = fetch_one(
        """
        SELECT (SELECT count(*) FROM workspace_matters WHERE organization_id = %s) AS matters,
               (SELECT count(*) FROM workspace_documents WHERE organization_id = %s) AS documents,
               (SELECT count(*) FROM workspace_artifacts WHERE organization_id = %s) AS drafts,
               (SELECT count(*) FROM organization_members WHERE organization_id = %s
                  AND status IN ('active','suspended')) AS members
        """,
        [context.id, context.id, context.id, context.id],
    )
    billing = fetch_one(
        "SELECT status, current_period_end FROM billing_subscriptions WHERE organization_id = %s "
        "ORDER BY id DESC LIMIT 1", [context.id])
    provisioning = fetch_one(
        "SELECT status, kind, error FROM provisioning_runs WHERE organization_id = %s "
        "ORDER BY created_at DESC LIMIT 1", [context.id])
    return to_jsonable({
        "organization": {"uid": context.uid, "name": context.name, "type": context.org_type},
        "lifecycle_state": context.lifecycle_state,
        "access_mode": ent.access_mode,
        "entitlement": {"plan_code": ent.plan_code, "version": ent.version,
                        "features": sorted(ent.features), "limits": ent.limits},
        "seats": None if context.personal else seats.summary(context.id),
        "billing": dict(billing) if billing else None,
        "provisioning": dict(provisioning) if provisioning else None,
        "counts": dict(counts),
        "grant": {"uid": grant["uid"], "kind": grant["kind"], "expires_at": grant["expires_at"]},
    })


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------

def list_grants(actor: Principal, *, status: str | None = None, organization_uid: str | None = None,
                limit: int = 50) -> list[dict[str, Any]]:
    require_capability("platform.support.request", who=actor)
    where, params = ["true"], []
    if status:
        where.append("g.status = %s")
        params.append(status)
    if organization_uid:
        where.append("o.org_uid::text = %s")
        params.append(organization_uid)
    rows = fetch_all(
        f"""
        SELECT g.grant_uid::text AS uid, g.kind, g.status, g.reason, g.incident_ref, g.granted_capabilities,
               g.write_requested, g.export_requested, g.created_at, g.approved_at, g.expires_at,
               g.revoked_at, g.review_required, g.reviewed_at,
               o.org_uid::text AS organization_uid, o.name AS organization_name,
               requester.email AS requested_by_email, approver.email AS approved_by_email,
               (SELECT count(*) FROM support_access_events e WHERE e.grant_id = g.id) AS events
        FROM support_grants g
        JOIN organizations o ON o.id = g.organization_id
        LEFT JOIN app_users requester ON requester.id = g.requested_by
        LEFT JOIN app_users approver ON approver.id = g.approved_by
        WHERE {' AND '.join(where)}
        ORDER BY g.created_at DESC LIMIT %s
        """,
        [*params, min(max(limit, 1), 200)],
    )
    return to_jsonable([dict(r) for r in rows])


def grant_detail(actor: Principal, grant_uid: str) -> dict[str, Any]:
    require_capability("platform.support.request", who=actor)
    grant = _grant(grant_uid)
    events = fetch_all(
        "SELECT event, action, resource_type, resource_id, detail, created_at, "
        "(SELECT email FROM app_users u WHERE u.id = actor_id) AS actor_email "
        "FROM support_access_events WHERE grant_id = %s ORDER BY created_at", [grant["id"]])
    grant.pop("id", None)
    return to_jsonable({**grant, "events": [dict(r) for r in events]})


def _grant(grant_uid: str) -> dict[str, Any]:
    try:
        row = fetch_one(
            "SELECT id, grant_uid::text AS uid, kind, status, organization_id, matter_id, requested_by, "
            "approved_by, reason, incident_ref, requested_capabilities, granted_capabilities, "
            "write_requested, export_requested, expires_at, review_required "
            "FROM support_grants WHERE grant_uid::text = %s", [grant_uid])
    except Exception:
        row = None
    if row is None:
        raise SupportError("not_found", "Not found.", status=404)
    return dict(row)


def _event(cur, grant_id: int, event: str, *, actor: Principal | None, action: str | None = None,
           resource_type: str | None = None, resource_id: str | None = None,
           detail: str | None = None) -> None:
    cur.execute(
        "INSERT INTO support_access_events (grant_id, event, action, resource_type, resource_id, detail, actor_id) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s)",
        [grant_id, event, action, resource_type, resource_id, (detail or None), actor.user_id if actor else None])


def _audit(cur, actor: Principal | None, event: str, *, org_id: int, grant_uid: str,
           reason: str | None = None, new: dict | None = None) -> None:
    """Into the customer's chain and the platform's.

    The customer's, because this happened to them; the platform's, because it
    was staff who did it. Neither record carries any of the customer's content.
    """
    authz_audit.change(cur, actor, event, organization_id=org_id, resource_type="support_grant",
                       resource_id=grant_uid, action="platform.support.request", reason=reason, new=new)
    try:
        authz_audit.change(cur, actor, event, organization_id=contexts.platform_context_id(),
                           resource_type="support_grant", resource_id=grant_uid,
                           action="platform.support.request", reason=reason, new=new)
    except Exception as exc:                                  # pragma: no cover
        log.debug("platform-side support audit suppressed: %s", exc)


def _notify_owners(cur, org_id: int, kind: str) -> None:
    """Tell the customer's owners that privileged support access is live.

    "Do not create an invisible universal backdoor": the customer finds out, at
    the time, through the same notice machinery as every other security event —
    which means it says what happened and nothing about their own data.
    """
    from Backend.notifications.security import notify_security

    notify_security(cur, "break_glass" if kind == "emergency" else "support_access",
                    organization_id=org_id, roles=("owner", "admin"), link="/settings/audit",
                    entity_type="support_grant")
