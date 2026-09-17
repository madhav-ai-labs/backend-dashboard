"""Authorization for external recipients of a resource share.

An external principal is a verified email identity with one trial window. It
can reach exactly the resources shared with it, with exactly the verbs each
share names, until the earliest of: the share's expiry, the identity's trial
end, revocation. Nothing about the surrounding workspace — the matter, other
resources, the organization — is reachable, and nothing an internal route
serves is reachable at all (the external session cookie is only ever sent to
`/external/*`, and no internal route recognizes it).

Decision order:
    identity missing / blocked / unverified     IDENTITY_UNVERIFIED
    resource missing or deleted                 RESOURCE_NOT_FOUND
    no share for this identity and resource     RESOURCE_ACCESS_DENIED
    share revoked                               SHARE_REVOKED
    share expired                               SHARE_EXPIRED
    trial window over (or never started)        TRIAL_EXPIRED
    resource type no longer shareable           POLICY_DENIED
    organization disabled external sharing      POLICY_DENIED
    item classified above the sharing ceiling   CONFIDENTIALITY_RESTRICTED
    verb not granted by the share               ACTION_NOT_PERMITTED
    otherwise                                   ALLOW (share)
"""
from __future__ import annotations

from datetime import datetime, timezone

from Backend.authz import clock, registry
from Backend.authz.resources import Resource
from Backend.db import fetch_all, fetch_one

EXTERNAL_VERBS = frozenset({"view", "comment", "download"})


def platform_setting(key: str, default):
    row = fetch_one("SELECT value FROM platform_settings WHERE key = %s", [key])
    return row["value"] if row else default


def _policy(org_id: int) -> dict:
    row = fetch_one("SELECT settings FROM org_policies WHERE organization_id = %s AND status = 'active'", [org_id])
    policy = dict(registry.DEFAULT_POLICY)
    if row:
        policy.update(row["settings"] or {})
    return policy


def active_shares(identity_id: int, resource: Resource) -> list[dict]:
    return fetch_all(
        """
        SELECT id, share_uid::text AS uid, organization_id, verbs, status, expires_at, revoked_at
        FROM resource_shares
        WHERE external_identity_id = %s AND resource_type = %s AND resource_id = %s AND organization_id = %s
        ORDER BY id DESC
        """,
        [identity_id, resource.type, resource.id, resource.org_id],
    )


def authorize(principal, action: str, resource: Resource | None, trace: list[str]):
    from Backend.authz.engine import _allow, _deny

    now = clock.now()
    rtype, verb = registry.split_action(action)
    identity = fetch_one(
        "SELECT id, verified_at, trial_started_at, trial_ends_at, status FROM external_identities WHERE id = %s",
        [principal.identity_id],
    )
    if not identity or identity.get("status") != "active" or identity.get("verified_at") is None:
        return _deny(action, "IDENTITY_UNVERIFIED", resource, trace)
    if resource is None or resource.id is None or (resource.state or {}).get("deleted"):
        return _deny(action, "RESOURCE_NOT_FOUND", resource, trace)
    if resource.type != rtype or rtype not in ("artifact", "document"):
        return _deny(action, "RESOURCE_ACCESS_DENIED", resource, trace)
    shares = active_shares(int(identity["id"]), resource)
    if not shares:
        return _deny(action, "RESOURCE_ACCESS_DENIED", resource, trace)
    live = [s for s in shares if s["status"] == "active" and s.get("revoked_at") is None]
    if not live:
        return _deny(action, "SHARE_REVOKED", resource, trace)
    live = [s for s in live if s["expires_at"] > now]
    if not live:
        return _deny(action, "SHARE_EXPIRED", resource, trace)
    if identity.get("trial_ends_at") is None or identity["trial_ends_at"] <= now:
        return _deny(action, "TRIAL_EXPIRED", resource, trace)
    allowed_types = platform_setting("external_share.allowed_resource_types", ["artifact", "document"])
    if resource.type not in allowed_types:
        return _deny(action, "POLICY_DENIED", resource, trace)
    policy = _policy(resource.org_id)
    if not policy.get("external_sharing_enabled", True):
        return _deny(action, "POLICY_DENIED", resource, trace)
    ceiling = policy.get("external_share_max_classification", "client_shareable")
    # The item's own classification governs sharing — someone allowed to
    # classify it marked it shareable. The matter around it is never exposed;
    # its classification already decided whether the sharer could reach it.
    if not registry.at_most(resource.classification, ceiling):
        return _deny(action, "CONFIDENTIALITY_RESTRICTED", resource, trace)
    if verb not in EXTERNAL_VERBS:
        return _deny(action, "ACTION_NOT_PERMITTED", resource, trace)
    granting = [s for s in live if verb in (s.get("verbs") or [])]
    if not granting:
        return _deny(action, "ACTION_NOT_PERMITTED", resource, trace)
    return _allow(action, f"share:{granting[0]['uid']}", resource, trace)
