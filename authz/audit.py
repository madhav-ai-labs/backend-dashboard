"""Authorization audit: structured events into the hash-chained audit stream.

Two kinds:

* **changes** — grants, roles, walls, memberships, shares, context switches…
  written inside the transaction that makes the change (`change`), so the
  change and its record commit together or not at all;
* **decisions** — sensitive allows (export, download, share, administration)
  and denials (`decision`), in their own transaction, never failing the
  request. Repeated identical denials are recorded once a minute.
"""
from __future__ import annotations

import threading
import time
from typing import Any

from Backend.authz.principal import Principal
from Backend.orchestration import audit as audit_stream

#: Verbs whose ALLOW is always recorded.
SENSITIVE_VERBS = frozenset({"export", "download", "share", "delete", "approve", "finalize", "classify", "assign"})

_recent_denials: dict[tuple, float] = {}
_denial_lock = threading.Lock()
DENIAL_DEDUP_S = 60.0


def _actor(principal: Principal | None) -> dict[str, Any]:
    if principal is None:
        return {"actor_type": "system"}
    return {
        "actor_type": principal.actor_type,
        "session_uid": principal.session_uid or principal.external_session_uid,
        "correlation_id": principal.correlation_id,
    }


def change(cur, principal: Principal | None, event_type: str, *, organization_id: int | None,
           resource_type: str | None = None, resource_id: Any = None, action: str | None = None,
           target_user_id: int | None = None, matter_id: int | None = None, feature: str | None = None,
           previous: Any = None, new: Any = None, reason: str | None = None,
           policy_version: int | None = None, metadata: dict | None = None) -> str:
    meta = dict(metadata or {})
    if reason:
        meta["reason"] = reason
    if principal is not None and principal.kind == "external":
        meta["external_identity_id"] = principal.identity_id
    return audit_stream.write(
        cur, event_type, organization_id=organization_id,
        actor_id=principal.user_id if principal is not None else None,
        resource_type=resource_type, resource_id=resource_id, metadata=meta,
        action=action, decision="ALLOW", target_user_id=target_user_id, matter_id=matter_id,
        feature=feature, previous_state=previous, new_state=new, policy_version=policy_version,
        **_actor(principal),
    )


def decision(principal: Principal, decision_obj, *, force: bool = False, metadata: dict | None = None) -> None:
    """Record a sensitive allow or any denial. Never raises."""
    try:
        resource = decision_obj.resource
        verb = decision_obj.action.rpartition(".")[2]
        if decision_obj.allowed and not force and verb not in SENSITIVE_VERBS:
            return
        if not decision_obj.allowed:
            key = (principal.kind, principal.user_id or principal.identity_id, decision_obj.action,
                   resource.uid if resource else None, decision_obj.reason)
            now = time.monotonic()
            with _denial_lock:
                if now - _recent_denials.get(key, -1e9) < DENIAL_DEDUP_S:
                    return
                _recent_denials[key] = now
                if len(_recent_denials) > 10_000:
                    _recent_denials.clear()
        # A denial is recorded against the principal's own context, never the
        # resource's: a cross-tenant probe must not write into the victim's
        # chain what the attacker tried (and must not reveal it there).
        org_id = principal.org_id
        if decision_obj.allowed and resource is not None:
            org_id = resource.org_id
        meta = dict(metadata or {})
        if principal.kind == "external":
            meta["external_identity_id"] = principal.identity_id
        if decision_obj.authz_version:
            # Which state of the organization's permissions produced this
            # decision. The engine has always populated it; recording it is
            # what makes "the cached decision was not stale" checkable after
            # the fact rather than merely asserted.
            meta.setdefault("authz_version", list(decision_obj.authz_version))
        audit_stream.record(
            "ACCESS_GRANTED" if decision_obj.allowed else "ACCESS_DENIED",
            organization_id=org_id,
            actor_id=principal.user_id,
            resource_type=resource.type if resource else None,
            resource_id=(resource.uid if resource and (decision_obj.allowed or resource.org_id == org_id) else None),
            metadata=meta,
            action=decision_obj.action,
            decision="ALLOW" if decision_obj.allowed else "DENY",
            reason_code=None if decision_obj.allowed else decision_obj.reason,
            permission_source=decision_obj.source,
            matter_id=(resource.matter_id if resource and resource.org_id == org_id else None),
            feature=resource.feature if resource else None,
            policy_version=decision_obj.policy_version,
            **_actor(principal),
        )
    except Exception:  # auditing never breaks the request it describes
        return
