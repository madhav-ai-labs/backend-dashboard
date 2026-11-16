"""The authorization engine: one decision procedure for every caller.

    authorize(principal, action, resource)   -> Decision
    authorize_capability(principal, cap)     -> Decision       (administration)
    principal_state(principal)               -> Decision       (no resource: corpus search, AI)
    effective_verbs(principal, resource)     -> set[str]       (UI shaping)
    visible_matter_ids(principal, verb)      -> list[int]|None (None = all in context)
    scope_sql(principal, rtype, verb, alias) -> (sql, params)  (lists, counts, search)

Decision order for a user in a firm (first match wins, then default deny):

     1  anonymous / inactive account             AUTHENTICATION_REQUIRED / IDENTITY_INACTIVE
     2  resource missing                         RESOURCE_NOT_FOUND
     3  resource in another context              CONTEXT_MISMATCH
     4  private to another user                  RESOURCE_ACCESS_DENIED
     4a organization not usable                  ORG_LIFECYCLE
     4b plan does not include the feature        ENTITLEMENT_MISSING
     4c context restricted to reading            ENTITLEMENT_READ_ONLY / ACCESS_FROZEN
     5  membership / seat not active             MEMBERSHIP_INACTIVE / SEAT_INACTIVE
     7  ethical wall                             ETHICAL_WALL
     8  explicit deny                            EXPLICIT_DENY
     9  classification above clearance          CONFIDENTIALITY_RESTRICTED
    10  resource state (finalized draft, ...)    RESOURCE_STATE
    11  organization policy                      POLICY_DENIED
    12  explicit grant                           ALLOW (grant)
    13  assignment / team / profile / role       ALLOW (assignment / profile)
    14  otherwise                                MATTER_ACCESS_REQUIRED / ACTION_NOT_PERMITTED

A Personal context's owner is allowed everything in it, subject to 3, 10 and
11. Organization ownership grants a member nothing; administrative capability
grants no content. Time-bound grants and assignments are filtered when the
snapshot is built and again by `_has_lapsed`, so an expired one never counts.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Iterable

from Backend.authz import clock, entitlements, principal as principal_mod, registry, resources as res
from Backend.authz.principal import Principal, Snapshot, _membership_valid
from Backend.authz.resources import Resource
from Backend.db import fetch_all

_PERSONAL_CAPABILITIES = frozenset({
    "matter.create", "export.create", "share.manage", "ownership.transfer", "audit.view", "access.review",
    "ops.view",
})

#: What a shared (matterless) calendar entry grants to anyone but its author.
_SHARED_VERBS = frozenset({"view", "comment"})

#: Verbs a finalized draft no longer accepts.
_FROZEN_VERBS = frozenset({"edit", "suggest", "delete", "classify"})

#: What a closed or archived matter still accepts on its own row — otherwise
#: nothing could reopen or clear it.
_MATTER_LIFECYCLE_VERBS = frozenset({"archive", "restore", "delete"})


@dataclass
class Decision:
    allowed: bool
    action: str
    reason: str
    source: str | None = None
    resource: Resource | None = None
    policy_version: int | None = None
    authz_version: tuple[int, int] | None = None
    trace: list[str] = field(default_factory=list)

    def __bool__(self) -> bool:
        return self.allowed

    def as_dict(self) -> dict:
        return {"decision": "ALLOW" if self.allowed else "DENY", "action": self.action, "reason_code": self.reason,
                "permission_source": self.source, "policy_version": self.policy_version,
                "resource_type": self.resource.type if self.resource else None,
                "resource_id": self.resource.uid if self.resource else None, "trace": list(self.trace)}


def _deny(action: str, reason: str, resource: Resource | None, trace: list[str],
          snap: Snapshot | None = None) -> Decision:
    trace.append(f"DENY {reason}")
    return Decision(False, action, reason, None, resource, snap.policy_version if snap else None,
                    snap.versions if snap else None, trace)


def _allow(action: str, source: str, resource: Resource | None, trace: list[str],
           snap: Snapshot | None = None) -> Decision:
    trace.append(f"ALLOW via {source}")
    return Decision(True, action, "ALLOW", source, resource, snap.policy_version if snap else None,
                    snap.versions if snap else None, trace)


# ---------------------------------------------------------------------------
# Snapshot helpers
# ---------------------------------------------------------------------------


def _grant_matches(g, resource: Resource, feature: str) -> bool:
    if g.feature is not None and g.feature != feature:
        return False
    if g.scope_type == "organization":
        return True
    if g.scope_type == "matter":
        return resource.matter_id is not None and g.matter_id == resource.matter_id
    if g.scope_type == "feature":
        return g.matter_id is None or g.matter_id == resource.matter_id
    if g.scope_type == "resource":
        return (resource.id is not None and g.resource_type == resource.type
                and g.resource_id == resource.id)
    return False


def _sources(snap: Snapshot, resource: Resource, user_id: int) -> list[tuple[frozenset[str], str, str]]:
    """(verbs, clearance, source) for the resource's feature, from profile and assignments."""
    rules = snap.rules
    feature = resource.feature
    out: list[tuple[frozenset[str], str, str]] = []
    scope = rules.get("matter_scope", "assigned")
    features = rules.get("features", {})
    if resource.matter_id is not None:
        if scope == "all":
            out.append((frozenset(features.get(feature, ())), rules.get("clearance", "internal"), "profile:all_matters"))
        for a in snap.assignments:
            if a.matter_id != resource.matter_id:
                continue
            r = a.rules if a.rules is not None else (rules if scope != "none" else None)
            if r is None:
                continue
            if a.scope_features is not None and feature not in a.scope_features and feature != "matter":
                continue
            out.append((frozenset(r.get("features", {}).get(feature, ())), r.get("clearance", "internal"),
                        f"assignment:{a.role}"))
    else:
        own = resource.created_by is not None and resource.created_by == user_id
        shared = resource.type == "event"          # the firm calendar is shared
        verbs = frozenset(features.get(feature, ()))
        if scope == "all" or own:
            source = "profile:all_matters" if scope == "all" else "profile:creator"
            out.append((verbs, rules.get("clearance", "internal"), source))
        elif shared and scope != "none":
            # Everyone sees the firm calendar; only its author changes an entry.
            out.append((verbs & _SHARED_VERBS, rules.get("clearance", "internal"), "profile:shared"))
    return out


# ---------------------------------------------------------------------------
# Resource decisions
# ---------------------------------------------------------------------------


#: What the person who attached a study file may always do with it.
_OWN_STUDY_VERBS: frozenset[str] = frozenset({"view", "delete"})


def study_material_reviewable(principal: Principal, resource: Resource | None, verb: str) -> bool:
    """Whether a study file that is somebody else's may be weighed for `verb` at all.

    A file attached to a Study Mode question is private to whoever attached
    it. The one exception is an organization that has said, in its policy, that
    it has to be able to review them (`study_material_reviewable`). Then the
    file stops being private **for viewing only**, and who may view it is
    decided as for any document outside a matter: by role and by explicit
    grant. Nobody but the uploader edits, replaces, shares, exports or deletes
    one, policy or not.
    """
    snap = principal.snapshot
    return bool(resource is not None and resource.type == "document" and resource.state.get("study_material")
                and verb == "view" and snap is not None
                and snap.policy.get(registry.STUDY_MATERIAL_POLICY, False) is True)


def withheld(principal: Principal, resource: Resource | None, verb: str = "view") -> bool:
    """Whether a resource is private to somebody else. For readers that list
    rows without going through `authorize` and must leave these out."""
    return bool(resource is not None and resource.private_owner is not None
                and resource.private_owner != principal.user_id
                and not study_material_reviewable(principal, resource, verb))


def authorize(principal: Principal, action: str, resource: Resource | None) -> Decision:
    rtype, verb = registry.split_action(action)
    trace: list[str] = [f"{principal.kind}:{principal.user_id or principal.service or principal.identity_id} "
                        f"{action} {resource.type + ':' + str(resource.uid) if resource else '-'}"]

    if principal.kind == "anonymous":
        return _deny(action, "AUTHENTICATION_REQUIRED", resource, trace)
    if principal.kind == "external":
        from Backend.authz import external

        return external.authorize(principal, action, resource, trace)
    if principal.kind == "service":
        # Services act on the public corpus and on their own bookkeeping only.
        # Work on a tenant's resources runs as the user who asked for it.
        return _deny(action, "SERVICE_SCOPE", resource, trace)
    if principal.kind == "support":
        # Support access reaches diagnostics, never content — unconditionally,
        # whatever the grant was approved for. Reading a customer's matters is
        # not something an incident needs, and an approval cannot grant it.
        return _deny(action, "SUPPORT_SCOPE", resource, trace)

    if principal.account_status not in (None, "active"):
        return _deny(action, "IDENTITY_INACTIVE", resource, trace)
    if resource is None:
        return _deny(action, "RESOURCE_NOT_FOUND", None, trace)
    if resource.type != rtype and not (rtype == "section" and resource.type in ("section", "matter")):
        return _deny(action, "ACTION_NOT_PERMITTED", resource, trace)
    context = principal.context
    if context is None or resource.org_id != context.id:
        return _deny(action, "CONTEXT_MISMATCH", resource, trace)
    if resource.private_owner is not None and resource.private_owner != principal.user_id:
        if not study_material_reviewable(principal, resource, verb):
            return _deny(action, "RESOURCE_ACCESS_DENIED", resource, trace)
        # Not an allow: it only stops being private. Whether this person may
        # view it is still decided below, by their role and grants.
        trace.append("policy: study material is reviewable")

    feature = resource.feature
    snap = principal.snapshot
    # 5, 6 identity, membership, seat — and from the commercial layer, the
    # organization's lifecycle, its plan's features and its access mode.
    block = _principal_block(principal, feature=feature, verb=verb, trace=trace)
    if block:
        return _deny(action, block, resource, trace, snap)

    if (resource.state.get("study_material") and resource.private_owner == principal.user_id
            and verb in _OWN_STUDY_VERBS):
        # Their own study file. It is theirs alone, so reading it and removing
        # it do not depend on what their role may do to the firm's documents:
        # a private file its owner could not delete would be nobody's to
        # delete. Its state still counts (a legal hold stops the removal).
        state = _state_block(resource, verb)
        if state:
            return _deny(action, state, resource, trace, snap)
        return _allow(action, "ownership:study_material", resource, trace, snap)

    if principal.personal_owner:
        trace.append("personal context owner")
        state = _state_block(resource, verb)
        if state:
            return _deny(action, state, resource, trace)
        return _allow(action, "ownership:personal", resource, trace)

    if snap is None or snap.membership is None:          # pragma: no cover - _principal_block covers it
        return _deny(action, "MEMBERSHIP_REQUIRED", resource, trace)
    if snap.role_key is None:
        # An active membership without a role grants no work by itself.
        trace.append("membership has no role")

    # 7 ethical wall
    if resource.matter_id is not None and resource.matter_id in snap.walled_matters:
        return _deny(action, "ETHICAL_WALL", resource, trace, snap)
    if resource.id is not None and (resource.type, resource.id) in snap.walled_resources:
        return _deny(action, "ETHICAL_WALL", resource, trace, snap)

    matching = [g for g in snap.grants if _grant_matches(g, resource, feature) and g.covers_verb(verb)]
    # 8 explicit deny
    denies = [g for g in matching if g.effect == "deny"]
    if denies:
        trace.append(f"deny grant {denies[0].uid}")
        return _deny(action, "EXPLICIT_DENY", resource, trace, snap)

    allows = [g for g in matching if g.effect == "allow"]
    sources = [s for s in _sources(snap, resource, principal.user_id) if verb in s[0]]
    if not allows and not sources:
        has_any = bool(_sources(snap, resource, principal.user_id)) or any(
            _grant_matches(g, resource, feature) and g.effect == "allow" for g in snap.grants)
        reason = "ACTION_NOT_PERMITTED" if has_any else (
            "MATTER_ACCESS_REQUIRED" if resource.matter_id is not None else "RESOURCE_ACCESS_DENIED")
        return _deny(action, reason, resource, trace, snap)

    # 9 classification: the highest clearance any granting source provides
    clearances = [s[1] for s in sources] + [g.clearance or snap.rules.get("clearance", "internal") for g in allows]
    clearance = max(clearances, key=registry.class_rank)
    trace.append(f"clearance {clearance}")
    if not registry.at_most(resource.classification, clearance):
        return _deny(action, "CONFIDENTIALITY_RESTRICTED", resource, trace, snap)
    if resource.matter_classification is not None and not registry.at_most(resource.matter_classification, clearance):
        return _deny(action, "CONFIDENTIALITY_RESTRICTED", resource, trace, snap)

    # 10 resource state
    state = _state_block(resource, verb)
    if state:
        return _deny(action, state, resource, trace, snap)

    # 11 organization policy
    policy_block = _policy_block(snap.policy, resource, verb, principal.user_id)
    if policy_block:
        trace.append(policy_block)
        return _deny(action, "POLICY_DENIED", resource, trace, snap)

    if allows:
        return _allow(action, f"grant:{allows[0].uid}", resource, trace, snap)
    return _allow(action, sources[0][2], resource, trace, snap)


def _principal_block(principal: Principal, *, feature: str | None = None, verb: str | None = None,
                     capability: str | None = None, trace: list[str] | None = None) -> str | None:
    """What stops this principal before any resource or capability is weighed.

    Identity, context, membership and seat — and, once the commercial layer
    lands, the organization's lifecycle state, its plan's feature set and its
    access mode. Extracted so `authorize`, `authorize_capability` and
    `principal_state` cannot drift apart: there is one copy of the rule.
    """
    if principal.account_status not in (None, "active"):
        return "IDENTITY_INACTIVE"
    context = principal.context
    if context is None:
        return "CONTEXT_MISMATCH"
    lifecycle_block = _lifecycle_block(context, verb=verb, capability=capability)
    if lifecycle_block:
        return lifecycle_block
    commercial = _commercial_block(context, feature=feature, verb=verb)
    if commercial:
        return commercial
    if principal.personal_owner:
        return None
    if context.personal:
        # Somebody else's Personal context is never reachable, by any role.
        return "CONTEXT_MISMATCH"
    snap = principal.snapshot
    if snap is None or snap.membership is None:
        return "MEMBERSHIP_REQUIRED"
    m = snap.membership
    if (m.get("seat_status") or "active") != "active" and m.get("status") == "active":
        return "SEAT_INACTIVE"
    if not _membership_valid(m, clock.now()):
        # suspended, departed, not started yet, or past its end date
        return "MEMBERSHIP_INACTIVE"
    return None


def _lifecycle_block(context, *, verb: str | None = None, capability: str | None = None) -> str | None:
    """What the organization's own state stops.

    Independent of billing and of membership. A suspended organization refuses
    content outright, while still letting its owner read the audit trail,
    export and lift the suspension — an owner locked out of their own
    workspace could do none of those. An archived or terminated one keeps every
    read verb, so the work stays readable and exportable while it is wound
    down. Nothing here deletes anything: retention is a separate lifecycle.

    With neither a verb nor a capability (the no-resource paths: corpus search,
    the AI surfaces) the question is "may anything be done here at all?", which
    a suspended organization answers no.
    """
    rules = registry.LIFECYCLE_ACCESS.get(context.lifecycle_state or "active")
    if rules is None:
        return "ORG_LIFECYCLE"                      # an unknown state fails closed
    if capability is not None:
        allowed_caps = rules["capabilities"]
        if allowed_caps is None:
            return None
        return None if capability in allowed_caps else "ORG_LIFECYCLE"
    allowed = rules["verbs"]
    if allowed is None:
        return None
    if verb is None:
        return None if allowed else "ORG_LIFECYCLE"
    return None if verb in allowed else "ORG_LIFECYCLE"


def _support_capability(principal: Principal, capability: str, trace: list[str]) -> Decision:
    """What an approved support grant allows.

    Only the capabilities that grant was approved for, and only the
    administrative ones — `export.create` is deliberately absent from every
    grant's set, so taking a copy of a customer's data is never something
    support access quietly includes. The grant's own expiry was checked when
    the principal was built, in the same query that found it.
    """
    if capability.startswith("platform."):
        # Staff keep their own platform capabilities through their normal
        # principal; a support principal is scoped to one customer.
        return _deny(capability, "SUPPORT_SCOPE", None, trace)
    if capability not in registry.CAPABILITIES:
        return _deny(capability, "ACTION_NOT_PERMITTED", None, trace)
    if principal.account_status not in (None, "active"):
        return _deny(capability, "IDENTITY_INACTIVE", None, trace)
    if capability not in principal.support_capabilities:
        return _deny(capability, "SUPPORT_SCOPE", None, trace)
    grant = principal.support_grant or {}
    return _allow(capability, f"support:{grant.get('kind', 'support')}", None, trace)


def _capability_commercial_block(principal: Principal, capability: str) -> str | None:
    """What the plan stops an administrative capability doing.

    Two rules. A capability whose allowance the plan does not include is an
    entitlement refusal (so the answer can say "your plan does not include
    this" rather than "you are not permitted"). And in a restricted context
    only the capabilities that let a customer see, export and fix things keep
    working — notably not inviting people or changing permissions.
    """
    context = principal.context
    if context is None:
        return None
    ent = entitlements.of(context)
    needed = registry.CAPABILITY_ALLOWANCES.get(capability)
    if needed is not None and not ent.has_allowance(needed):
        return "ENTITLEMENT_MISSING"
    if ent.access_mode != "full" and capability not in registry.CAPABILITIES_WHEN_RESTRICTED:
        return "ACCESS_FROZEN" if ent.access_mode == "frozen" else "ENTITLEMENT_READ_ONLY"
    return None


def _commercial_block(context, *, feature: str | None, verb: str | None) -> str | None:
    """What the context's plan and access mode stop.

    Applies to the Personal owner too — a self-serve plan is exactly that
    path's commercial relationship. Two separate questions:

    * does the plan include this feature at all (a plan change),
    * and is the context restricted to reading (a billing state).

    A restricted context keeps every read verb, so a firm whose card failed can
    still open, read and export the work it already has. Only new work stops.
    """
    ent = entitlements.of(context)
    if feature is not None and not ent.has_feature(feature):
        return "ENTITLEMENT_MISSING"
    if verb is not None and ent.access_mode != "full" and verb not in registry.READ_VERBS:
        return "ACCESS_FROZEN" if ent.access_mode == "frozen" else "ENTITLEMENT_READ_ONLY"
    return None


def principal_state(principal: Principal) -> Decision:
    """May this principal work in its context at all?

    For the paths that have no resource row to authorize — corpus search, the
    AI surfaces, diagnostics — so they still answer to account state,
    membership, seat and (later) the plan, instead of to the session cookie
    alone.
    """
    action = "context.use"
    trace = [f"{principal.kind}:{principal.user_id or principal.service or principal.identity_id} {action}"]
    if principal.kind == "anonymous":
        return _deny(action, "AUTHENTICATION_REQUIRED", None, trace)
    if principal.kind == "external":
        # An external recipient reaches one shared resource, never a context.
        return _deny(action, "CONTEXT_MISMATCH", None, trace)
    if principal.kind == "service":
        # Corpus workers act for the platform and have no membership to weigh.
        return _allow(action, f"service:{principal.service}", None, trace)
    block = _principal_block(principal, trace=trace)
    if block:
        return _deny(action, block, None, trace, principal.snapshot)
    source = "ownership:personal" if principal.personal_owner else f"role:{principal.snapshot.role_key}"
    return _allow(action, source, None, trace, principal.snapshot)


def _state_block(resource: Resource, verb: str) -> str | None:
    state = resource.state or {}
    if resource.type == "artifact" and state.get("workflow_state") == "finalized" and verb in _FROZEN_VERBS:
        return "RESOURCE_STATE"
    if state.get("deleted") and verb != "restore":
        return "RESOURCE_NOT_FOUND"
    # A closed or archived matter freezes its contents: the work stays readable
    # and exportable, and stops accepting changes until it is restored. The
    # matter row keeps its own lifecycle verbs, or nothing could reopen it.
    if state.get("matter_status") in registry.FROZEN_MATTER_STATUSES:
        allowed = registry.READ_VERBS | (_MATTER_LIFECYCLE_VERBS if resource.type == "matter" else {"restore"})
        if verb not in allowed:
            return "RESOURCE_STATE"

    # Retention. `archived` keeps reading and export; `marked_for_deletion`
    # keeps only reading and the restore that cancels it; `deleted` means the
    # payload is gone and the row is a tombstone.
    retention = state.get("retention_state") or "active"
    if retention == "deleted":
        return "RETENTION_DELETED"
    if retention == "marked_for_deletion" and verb not in (registry.READ_VERBS | {"restore"}):
        return "RETENTION_SCHEDULED"
    if retention == "archived" and verb not in (registry.READ_VERBS | {"restore", "archive"}):
        return "RESOURCE_STATE"

    # A legal hold is a preservation obligation, so it blocks exactly one thing:
    # destroying the item. Reading and exporting are unaffected — a hold must
    # never become a way to hide evidence.
    if state.get("legal_hold") and verb == "delete":
        return "LEGAL_HOLD"
    return None


def _policy_block(policy: dict, resource: Resource, verb: str, user_id: int | None) -> str | None:
    if verb == "export" and not policy.get("export_enabled", True):
        return "policy: export disabled"
    if verb == "share" and not policy.get("external_sharing_enabled", True):
        return "policy: external sharing disabled"
    if verb == "approve" and not policy.get("self_approval_allowed", False) and resource.created_by == user_id:
        return "policy: self-approval not allowed"
    return None


def effective_verbs(principal: Principal, resource: Resource | None) -> set[str]:
    if resource is None:
        return set()
    rtype = resource.type if resource.type in registry.RESOURCE_TYPES else "matter"
    return {v for v in registry.VERBS if authorize(principal, f"{rtype}.{v}", resource).allowed}


# ---------------------------------------------------------------------------
# Capabilities (administration)
# ---------------------------------------------------------------------------


def staff_mfa_missing(principal: Principal) -> bool:
    """Whether this member of staff must turn on two-factor before acting.

    Platform capabilities reach every customer: prices, provisioning, support
    access. A password alone is not enough to hold them. Only weighed when
    sign-in is enforced at all — with `AUTH_DISABLED` there is no sign-in for a
    second factor to protect — and `PLATFORM_REQUIRE_2FA=false` is the
    deployment's explicit way to switch it off.
    """
    from Backend.config import get_settings

    settings = get_settings()
    return bool(settings.platform_require_2fa) and not settings.auth_disabled and not principal.mfa_enabled


def authorize_capability(principal: Principal, capability: str) -> Decision:
    trace = [f"{principal.kind}:{principal.user_id} capability {capability}"]
    if principal.kind == "support":
        if staff_mfa_missing(principal):
            return _deny(capability, "MFA_REQUIRED", None, trace)
        return _support_capability(principal, capability, trace)
    if capability.startswith("platform."):
        if capability not in registry.PLATFORM_CAPABILITIES:
            return _deny(capability, "ACTION_NOT_PERMITTED", None, trace)
        if principal.kind != "user" or not principal.platform_staff:
            return _deny(capability, "PLATFORM_STAFF_REQUIRED", None, trace)
        if capability in registry.PLATFORM_ADMIN_CAPABILITIES and principal.platform_role != "admin":
            # Staff read; admins change. Editing prices, provisioning a customer
            # or approving support access is not a read.
            return _deny(capability, "PLATFORM_STAFF_REQUIRED", None, trace)
        if staff_mfa_missing(principal):
            return _deny(capability, "MFA_REQUIRED", None, trace)
        # A Command Center capability needs more than a role: somebody has to
        # have given it, by name, with a reason. The nine older capabilities
        # are not in this set and so keep answering to the role alone, which is
        # what keeps every live staff account working exactly as before.
        #
        # Without this, widening the vocabulary widens everyone's power: adding
        # the keys alone handed 48 of them to every existing admin, including
        # suspending an account and approving a refund.
        if capability in registry.PLATFORM_GRANTED_CAPABILITIES:
            org_id = principal.context.id if principal.context else None
            if not principal.holds_platform(capability, org_id):
                return _deny(capability, "PLATFORM_GRANT_REQUIRED", None, trace)
        return _allow(capability, f"platform:{principal.platform_role}", None, trace)
    if capability not in registry.CAPABILITIES:
        return _deny(capability, "ACTION_NOT_PERMITTED", None, trace)
    if principal.kind != "user":
        return _deny(capability, "AUTHENTICATION_REQUIRED", None, trace)
    snap = principal.snapshot
    # Identity, context, lifecycle and membership. The commercial part of
    # `_principal_block` is skipped here (no feature, no verb) because a
    # capability is administration, and administration is how a customer puts a
    # lapsed subscription right — it is weighed separately just below.
    block = _principal_block(principal, capability=capability, trace=trace)
    if block:
        return _deny(capability, block, None, trace, snap)
    commercial = _capability_commercial_block(principal, capability)
    if commercial:
        return _deny(capability, commercial, None, trace, snap)
    if principal.personal_owner:
        if capability in _PERSONAL_CAPABILITIES:
            return _allow(capability, "ownership:personal", None, trace)
        return _deny(capability, "PERSONAL_CONTEXT", None, trace)
    if snap is None or snap.membership is None:          # pragma: no cover - _principal_block covers it
        return _deny(capability, "MEMBERSHIP_REQUIRED", None, trace, snap)
    if capability == "export.create" and not snap.policy.get("export_enabled", True):
        return _deny(capability, "POLICY_DENIED", None, trace, snap)
    if capability in snap.rules.get("capabilities", ()):
        return _allow(capability, f"role:{snap.role_key}", None, trace, snap)
    return _deny(capability, "ADMIN_PERMISSION_REQUIRED", None, trace, snap)


# ---------------------------------------------------------------------------
# Lists: the authorized candidate set
# ---------------------------------------------------------------------------

_RANK_SQL = ("(array_position(ARRAY['client_shareable','internal','confidential','privileged',"
             "'highly_restricted']::text[], {col}) - 1)")

#: resource type -> (table alias columns): creator column, features the rows may carry
_LIST_SPECS: dict[str, dict] = {
    "document": {"creator": "uploaded_by_user_id", "features": ("documents", "evidence", "strategy"),
                 "feature_col": "feature"},
    "artifact": {"creator": "created_by_user_id", "features": ("drafting",)},
    "session": {"creator": "user_id", "features": ("research",), "private_matterless": True},
    "event": {"creator": "created_by_user_id", "features": ("calendar",), "shared_matterless": True},
}


def _candidate_matter_ids(principal: Principal) -> set[int] | None:
    snap = principal.snapshot
    if snap is None:
        return set()
    if snap.rules.get("matter_scope") == "all":
        return None
    ids = {a.matter_id for a in snap.assignments}
    ids |= {g.matter_id for g in snap.grants if g.effect == "allow" and g.matter_id is not None}
    return ids


def visible_matter_ids(principal: Principal, verb: str = "view") -> list[int] | None:
    """Matters this principal may `verb` in its context. None means every
    matter in the context (the Personal owner)."""
    if principal.personal_owner:
        return None
    if principal.kind != "user" or principal.context is None or principal.context.personal:
        return []
    candidates = _candidate_matter_ids(principal)
    if candidates is None:
        rows = fetch_all("SELECT id FROM workspace_matters WHERE organization_id = %s", [principal.context.id])
        candidates = {int(r["id"]) for r in rows}
    matters = res.matters_by_id(sorted(candidates))
    return sorted(mid for mid, m in matters.items()
                  if m.org_id == principal.context.id and authorize(principal, f"matter.{verb}", m).allowed)


def scope_sql(principal: Principal, resource_type: str, verb: str, alias: str) -> tuple[str, list]:
    """A WHERE fragment restricting `alias` (a row of `resource_type`) to what
    the principal may `verb`. Always includes the context filter."""
    spec = _LIST_SPECS[resource_type]
    if principal.kind != "user" or principal.context is None:
        return "FALSE", []
    if _commercial_block(principal.context, feature=None, verb=verb):
        # A restricted context cannot write, so no row is a candidate for a
        # write verb. The same answer `authorize` gives, in SQL.
        return "FALSE", []
    org = principal.context.id
    creator_col = f"{alias}.{spec['creator']}"
    # Resource state, as `_state_block` applies it per row.
    state_sql = ""
    if resource_type == "artifact" and verb in _FROZEN_VERBS:
        state_sql += f" AND {alias}.workflow_state <> 'finalized'"
    if resource_type == "document" and verb != "restore":
        state_sql += f" AND {alias}.is_deleted = false"
    # Retention, as `_state_block` applies it per row: a purged item is gone
    # from every list, and one scheduled for deletion is readable but not
    # workable. The matter's own state counts too, through the join below.
    state_sql += f" AND {alias}.retention_state <> 'deleted'"
    if verb not in (registry.READ_VERBS | {"restore"}):
        state_sql += (f" AND {alias}.retention_state = 'active'"
                      f" AND NOT EXISTS (SELECT 1 FROM workspace_matters rm WHERE rm.id = {alias}.matter_id"
                      f" AND rm.retention_state <> 'active')")
    # A study file is its uploader's alone, as `authorize` applies per row
    # through `private_owner`: somebody else's is in no list, whatever the role,
    # unless the organization's policy makes them reviewable, and then only for
    # viewing. Last in the fragment, so its parameter is the last one.
    private_sql, private_params = "", []
    if resource_type == "document":
        probe = Resource(type="document", id=None, uid=None, org_id=org, matter_id=None, feature="documents",
                         state={"study_material": True})
        if not study_material_reviewable(principal, probe, verb):
            # COALESCE: a document with no origin must compare false, not NULL,
            # or `NOT (...)` would drop every ordinary document outside a matter.
            private_sql = (f" AND NOT ({alias}.matter_id IS NULL AND COALESCE({alias}.metadata->>'origin', '') = %s"
                           f" AND {alias}.uploaded_by_user_id IS DISTINCT FROM %s)")
            private_params = [res.STUDY_ORIGIN, principal.user_id]
    if principal.personal_owner:
        sql = f"{alias}.organization_id = %s{state_sql}{private_sql}"
        return sql, [org] + private_params
    if principal.context.personal:
        return "FALSE", []

    snap = principal.snapshot
    feature_col = f"{alias}.{spec['feature_col']}" if spec.get("feature_col") else None
    rank = _RANK_SQL.format(col=f"{alias}.classification")

    # (matter, feature, clearance rank) triples for every matter the principal
    # can reach in a feature that grants the verb.
    mids: list[int] = []
    feats: list[str] = []
    ranks: list[int] = []
    candidates = _candidate_matter_ids(principal)
    if candidates is None:
        candidates = {int(r["id"]) for r in fetch_all(
            "SELECT id FROM workspace_matters WHERE organization_id = %s", [org])}
    matters = res.matters_by_id(sorted(candidates))
    for mid, m in matters.items():
        if m.org_id != org:
            continue
        for feature in spec["features"]:
            probe = Resource(type=resource_type, id=None, uid=None, org_id=org, matter_id=mid, feature=feature,
                             classification="client_shareable", matter_classification=m.classification,
                             state=dict(m.state))
            decision = authorize(principal, f"{resource_type}.{verb}", probe)
            if decision.allowed:
                mids.append(mid)
                feats.append(feature)
                ranks.append(_clearance_rank(principal, probe, verb))

    # Matterless rows.
    matterless_parts: list[str] = []
    matterless_params: list = []
    for feature in spec["features"]:
        base = Resource(type=resource_type, id=None, uid=None, org_id=org, matter_id=None, feature=feature,
                        classification="client_shareable", created_by=principal.user_id)
        own_decision = authorize(principal, f"{resource_type}.{verb}", base)
        if not own_decision.allowed:
            continue
        feature_match = f"{feature_col} = %s" if feature_col else "TRUE"
        feature_params = [feature] if feature_col else []
        r = _clearance_rank(principal, base, verb)
        scope_all = snap.rules.get("matter_scope") == "all"
        if spec.get("private_matterless"):
            who = f"{creator_col} = %s"
            who_params = [principal.user_id]
        elif scope_all or (spec.get("shared_matterless") and snap.rules.get("matter_scope") != "none"
                           and verb in _SHARED_VERBS):
            who, who_params = "TRUE", []
        else:
            who = f"{creator_col} = %s"
            who_params = [principal.user_id]
        matterless_parts.append(f"({feature_match} AND {who} AND {rank} <= %s)")
        matterless_params += feature_params + who_params + [r]

    # Resource-level allow grants, each checked in full; and resource-level
    # denies and walls, always excluded.
    allow_ids: list[int] = []
    for g in snap.grants:
        if g.effect == "allow" and g.scope_type == "resource" and g.resource_type == resource_type:
            target = res.by_type_id(resource_type, g.resource_id)
            if target is not None and authorize(principal, f"{resource_type}.{verb}", target).allowed:
                allow_ids.append(int(g.resource_id))
    deny_ids = [int(g.resource_id) for g in snap.grants
                if g.effect == "deny" and g.scope_type == "resource" and g.resource_type == resource_type
                and g.covers_verb(verb)]
    deny_ids += [rid for (rt, rid) in snap.walled_resources if rt == resource_type]

    feature_expr = feature_col if feature_col else "%s"
    feature_expr_params = [] if feature_col else [spec["features"][0]]
    in_matter = (f"EXISTS (SELECT 1 FROM unnest(%s::bigint[], %s::text[], %s::int[]) AS acc(mid, feat, rnk) "
                 f"WHERE acc.mid = {alias}.matter_id AND acc.feat = {feature_expr} AND {rank} <= acc.rnk)")
    matterless = " OR ".join(matterless_parts) or "FALSE"
    sql = (f"{alias}.organization_id = %s AND ("
           f"({alias}.matter_id IS NOT NULL AND {in_matter})"
           f" OR ({alias}.matter_id IS NULL AND ({matterless}))"
           f" OR {alias}.id = ANY(%s)"
           f") AND NOT ({alias}.id = ANY(%s)){state_sql}{private_sql}")
    params = ([org, mids, feats, ranks] + feature_expr_params + matterless_params + [allow_ids, deny_ids]
              + private_params)
    return sql, params


def _clearance_rank(principal: Principal, probe: Resource, verb: str) -> int:
    """The highest classification rank the principal may `verb` at this place."""
    snap = principal.snapshot
    sources = [s for s in _sources(snap, probe, principal.user_id) if verb in s[0]]
    feature = probe.feature
    allows = [g for g in snap.grants
              if g.effect == "allow" and _grant_matches(g, probe, feature) and g.covers_verb(verb)]
    clearances = [s[1] for s in sources] + [g.clearance or snap.rules.get("clearance", "internal") for g in allows]
    if not clearances:
        return -1
    return registry.class_rank(max(clearances, key=registry.class_rank))


def authorize_many(principal: Principal, pairs: Iterable[tuple[str, Resource | None]]) -> list[Decision]:
    """Several decisions for one principal, in order.

    The principal's snapshot is loaded once and reused, so a review screen
    asking "what can this person do here?" costs one snapshot rather than one
    per verb — and answers with the same procedure as a single request.
    """
    return [authorize(principal, action, resource) for action, resource in pairs]
