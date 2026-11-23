"""What the audit stream already saw, finally looked at.

    security.findings()                     the detectors, run now
    security.lockouts()                     who cannot sign in
    security.clear_lockout(actor, uid, …)    and letting one of them back in

## Three named gaps, partly closed — and the part that stays open

`compliance/CONTROL_REGISTER.md` lists twelve gaps. Three of them say the same
thing in different words:

    MON-001  Alert on mass downloads.
    MON-002  Alert on abnormal cross-matter access attempts.
    MON-010  Alert on unusual AI-provider data volume.
    "The event is audited; nothing alerts on it."

Every one of those events is already in `audit_events` — exports, denials with
their reason codes, external transfers. What was missing was anything that
looked. The detectors below look.

**They do not page anybody**, and that half of each gap stays open: paging
needs a channel that does not exist in these repositories, which the registry
records as `platform.operator_paging`, `not_implemented`. So this moves three
controls from "nothing looks at it" to "something looks at it and writes it on
a screen", and the register should say exactly that rather than Implemented.

## A finding is not a record

The detectors compute from the audit stream on every read, so they are always
current and there is no second table to drift. Nothing is stored, because
nothing here is a decision — and when a finding *is* worth acting on, there are
already two things that hold state for it: an incident, or a support case.

## No resource ids

A denial row carries the resource somebody was refused, and a resource id names
a matter. The findings read the actor, the organization, the action, the reason
code and the count, and never the resource. `authz_leakage_check` already
proves the audit layer writes a cross-firm probe *without* the victim's
resource id; this is the same rule on the reading side.
"""
from __future__ import annotations

import logging
from typing import Any

from Backend.authz import audit as authz_audit, settings as platform_settings
from Backend.authz.principal import Principal
from Backend.db import fetch_all, fetch_one, table_exists
from Backend.governance import sensitive
from Backend.trust import TrustError

log = logging.getLogger(__name__)

#: Reason codes that mean somebody hit a boundary rather than mistyped a URL.
#: `RESOURCE_NOT_FOUND` is in the list because that is what a cross-tenant
#: probe is answered with: an inaccessible resource and a missing one look
#: identical on purpose, so the *pattern* is the only signal there is.
BOUNDARY_REASONS = ("CONTEXT_MISMATCH", "MATTER_ACCESS_REQUIRED", "ETHICAL_WALL",
                    "RESOURCE_ACCESS_DENIED", "RESOURCE_NOT_FOUND", "CONFIDENTIALITY_RESTRICTED")

#: Each detector, what it watches, and the control it partly answers. The
#: thresholds are settings so they can be tuned without a deployment; the
#: defaults are deliberately loose, because a detector nobody trusts gets
#: ignored and a detector that never fires gets removed.
DETECTORS: dict[str, dict[str, Any]] = {
    "mass_download": {
        "control": "MON-001",
        "watches": "Exports created by one account in the window.",
        "setting": "security.mass_download_threshold",
        "default": 10,
    },
    "cross_matter_probing": {
        "control": "MON-002",
        "watches": "Refusals at an access boundary by one account in the window.",
        "setting": "security.boundary_denial_threshold",
        "default": 15,
    },
    "external_volume": {
        "control": "MON-010",
        "watches": "Transfers to an external model by one workspace in the window.",
        "setting": "security.external_transfer_threshold",
        "default": 100,
    },
    "failed_logins": {
        "control": None,
        "watches": "Failed sign-ins in the window, overall and by address.",
        "setting": "security.failed_login_threshold",
        "default": 20,
    },
}

#: Said on every surface that shows a finding. The half of each control that is
#: still open, in words, so nobody reads a dashboard as an alerting system.
PAGING_NOTE = ("These are detections, not alerts. Nothing pages anybody: a paging channel is not "
               "in this repository, which the product registry records as not implemented. "
               "A finding worth acting on becomes an incident or a support case.")


def _threshold(name: str) -> int:
    spec = DETECTORS[name]
    return max(1, platform_settings.get_int(spec["setting"], int(spec["default"])))


def findings(*, hours: int = 24) -> dict[str, Any]:
    """Run every detector over the window. Computed, never stored."""
    hours = max(1, min(int(hours), 24 * 30))
    if not table_exists("audit_events"):
        return {"configured": False, "window_hours": hours, "findings": [],
                "detectors": DETECTORS, "note": PAGING_NOTE}
    out: list[dict[str, Any]] = []
    out += _mass_download(hours)
    out += _cross_matter(hours)
    out += _external_volume(hours)
    out += _failed_logins(hours)
    return {
        "configured": True,
        "window_hours": hours,
        "findings": sorted(out, key=lambda f: -int(f["count"])),
        "detectors": {name: {**spec, "threshold": _threshold(name)}
                      for name, spec in DETECTORS.items()},
        "note": PAGING_NOTE,
    }


def _mass_download(hours: int) -> list[dict[str, Any]]:
    """MON-001. Exports are audited as EXPORT_CREATED with the actor on them."""
    threshold = _threshold("mass_download")
    rows = fetch_all(
        """
        SELECT e.actor_id, u.email AS actor, o.name AS organization,
               o.org_uid::text AS organization_uid, count(*) AS n, max(e.created_at) AS latest
          FROM audit_events e
          LEFT JOIN app_users u ON u.id = e.actor_id
          LEFT JOIN organizations o ON o.id = e.organization_id
         WHERE e.event_type = 'EXPORT_CREATED'
           AND e.created_at > NOW() - make_interval(hours => %s)
         GROUP BY e.actor_id, u.email, o.name, o.org_uid
        HAVING count(*) >= %s
         ORDER BY count(*) DESC LIMIT 50
        """,
        [hours, threshold])
    return [{"detector": "mass_download", "control": "MON-001", "severity": "high",
             "actor": r["actor"], "organization": r["organization"],
             "organization_uid": r["organization_uid"], "count": int(r["n"]),
             "latest": r["latest"], "threshold": threshold,
             "detail": f"{r['n']} exports created in the window."} for r in rows]


def _cross_matter(hours: int) -> list[dict[str, Any]]:
    """MON-002. Every refusal is audited with its reason code and no resource id."""
    threshold = _threshold("cross_matter_probing")
    rows = fetch_all(
        """
        SELECT e.actor_id, u.email AS actor, o.name AS organization,
               o.org_uid::text AS organization_uid, count(*) AS n,
               count(DISTINCT e.reason_code) AS reasons, max(e.created_at) AS latest,
               array_agg(DISTINCT e.reason_code) AS reason_codes
          FROM audit_events e
          LEFT JOIN app_users u ON u.id = e.actor_id
          LEFT JOIN organizations o ON o.id = e.organization_id
         WHERE e.decision = 'DENY' AND e.reason_code = ANY(%s)
           AND e.created_at > NOW() - make_interval(hours => %s)
         GROUP BY e.actor_id, u.email, o.name, o.org_uid
        HAVING count(*) >= %s
         ORDER BY count(*) DESC LIMIT 50
        """,
        [list(BOUNDARY_REASONS), hours, threshold])
    return [{"detector": "cross_matter_probing", "control": "MON-002", "severity": "high",
             "actor": r["actor"], "organization": r["organization"],
             "organization_uid": r["organization_uid"], "count": int(r["n"]),
             "latest": r["latest"], "threshold": threshold,
             # Reason codes, never the resource that was refused: a resource id
             # names a matter, and the pattern is the signal here.
             "reason_codes": [c for c in (r["reason_codes"] or []) if c],
             "detail": f"{r['n']} refusals at an access boundary in the window."} for r in rows]


def _external_volume(hours: int) -> list[dict[str, Any]]:
    """MON-010. A transfer to an external model is audited as it happens."""
    threshold = _threshold("external_volume")
    rows = fetch_all(
        """
        SELECT o.name AS organization, o.org_uid::text AS organization_uid,
               count(*) AS n, max(e.created_at) AS latest
          FROM audit_events e LEFT JOIN organizations o ON o.id = e.organization_id
         WHERE e.event_type = 'EXTERNAL_LLM_TRANSFER'
           AND e.created_at > NOW() - make_interval(hours => %s)
         GROUP BY o.name, o.org_uid
        HAVING count(*) >= %s
         ORDER BY count(*) DESC LIMIT 50
        """,
        [hours, threshold])
    return [{"detector": "external_volume", "control": "MON-010", "severity": "normal",
             "actor": None, "organization": r["organization"],
             "organization_uid": r["organization_uid"], "count": int(r["n"]),
             "latest": r["latest"], "threshold": threshold,
             "detail": f"{r['n']} transfers to an external model in the window."} for r in rows]


def _failed_logins(hours: int) -> list[dict[str, Any]]:
    """Not one of the named controls, and the cheapest signal there is."""
    threshold = _threshold("failed_logins")
    row = fetch_one(
        "SELECT count(*) AS n, max(created_at) AS latest FROM audit_events "
        "WHERE event_type = 'AUTH_LOGIN_FAILED' AND created_at > NOW() - make_interval(hours => %s)",
        [hours]) or {}
    count = int(row.get("n") or 0)
    if count < threshold:
        return []
    return [{"detector": "failed_logins", "control": None, "severity": "normal",
             "actor": None, "organization": None, "organization_uid": None,
             "count": count, "latest": row.get("latest"), "threshold": threshold,
             # No address: a list of addresses somebody tried is a list of
             # addresses, and this is a count worth looking at, not a target
             # list worth keeping.
             "detail": f"{count} failed sign-ins in the window, across all accounts."}]


# ---------------------------------------------------------------------------
# Lockouts
# ---------------------------------------------------------------------------

def lockouts() -> dict[str, Any]:
    """Who cannot sign in, and why.

    Two mechanisms, because there are two: `user_credentials` locks an account
    after repeated failures, and `login_throttle` counts attempts against an
    address that may not have an account at all. The second holds only a hash
    of the address, so it is reported as a count and never as a list of who.
    """
    accounts = fetch_all(
        """
        SELECT u.user_uid::text AS user_uid, u.email, c.failed_attempts, c.locked_until
          FROM user_credentials c JOIN app_users u ON u.id = c.user_id
         WHERE c.locked_until IS NOT NULL AND c.locked_until > NOW()
         ORDER BY c.locked_until DESC LIMIT 100
        """) if table_exists("user_credentials") else []
    throttled = fetch_one(
        "SELECT count(*) AS n FROM login_throttle WHERE locked_until IS NOT NULL "
        "AND locked_until > NOW()") if table_exists("login_throttle") else None
    return {
        "accounts": [dict(r) for r in accounts],
        # A count, not a list: the table holds a hash of the address precisely
        # so that nobody can read back who was trying.
        "addresses_throttled": int((throttled or {}).get("n") or 0),
        "addresses_note": "Counted, not listed: the throttle stores a hash of the address so that "
                          "who was trying cannot be read back from it.",
    }


def clear_lockout(actor: Principal, user_uid: str, *, reason: str,
                  password: str | None = None, totp: str | None = None) -> dict[str, Any]:
    """Let somebody locked out by failed attempts sign in again.

    The one security *action* here, and it only ever lifts a restriction.
    Imposing one is `platform.users.suspend` or `platform.users.restrict`, which
    already exist in `directory/people.py` — there is deliberately no second way
    to stop somebody signing in.

    It does not touch a suspension: an account suspended by staff stays
    suspended, because clearing a lockout must not become a quiet way to undo
    that.
    """
    # The capability first, before any lookup or any word about this
    # deployment. `perform` below checks it again, which is a dictionary
    # lookup against a cached grant set; without this line a caller with no
    # permission learned whether a uid existed, what an account's status
    # was, or which schema file is unapplied.
    sensitive.gate(actor, "platform.security.restrict")
    account = fetch_one(
        "SELECT id, user_uid::text AS uid, email, status FROM app_users WHERE user_uid::text = %s",
        [user_uid])
    if account is None:
        raise TrustError("not_found", "No such account.", status=404)
    locked = fetch_one(
        "SELECT failed_attempts, locked_until FROM user_credentials WHERE user_id = %s",
        [account["id"]])
    if locked is None or locked["locked_until"] is None:
        raise TrustError("conflict", "That account is not locked out.", status=409)

    with sensitive.perform(actor, "platform.security.restrict", action="security.clear_lockout",
                           payload={"user_uid": user_uid, "action": "clear_lockout"},
                           reason=reason,
                           impact="Lets the account try to sign in again. A suspension, if there "
                                  "is one, is untouched.",
                           target_type="account", target_id=user_uid,
                           password=password, totp=totp) as cur:
        cur.execute(
            "UPDATE user_credentials SET failed_attempts = 0, locked_until = NULL, "
            "updated_at = NOW() WHERE user_id = %s AND locked_until IS NOT NULL RETURNING user_id",
            [account["id"]])
        if cur.fetchone() is None:
            raise TrustError("conflict", "That lockout cleared while this was being decided.",
                             status=409)
        authz_audit.change(cur, actor, "PLATFORM_LOCKOUT_CLEARED",
                           organization_id=_platform_org(), resource_type="account",
                           resource_id=user_uid, action="platform.security.restrict",
                           target_user_id=int(account["id"]), reason=reason,
                           previous={"locked_until": str(locked["locked_until"]),
                                     "failed_attempts": locked["failed_attempts"]},
                           new={"locked_until": None})
    return {"uid": user_uid, "cleared": True,
            "account_status": account["status"],
            "note": ("The account is suspended, so clearing the lockout does not let it sign in. "
                     "Reactivating is a different action."
                     if account["status"] != "active" else
                     "The account can sign in again.")}


def _platform_org() -> int | None:
    try:
        from Backend.authz.contexts import platform_context_id

        return platform_context_id()
    except Exception:  # noqa: BLE001 - an audit row with no tenant is still written
        return None
