"""The canonical vocabulary of authorization: actions, features, resource types,
classification tiers, capabilities and the default role/profile set.

Nothing else in the codebase invents an action name. A feature asks for
`draft.approve`; the engine knows what `approve` means on a draft, which
feature a draft belongs to, and which classification it carries.

Actions are ``<resource_type>.<verb>``. Verbs are deliberately non-monotonic —
`edit` never implies `approve`, `view` never implies `download` — so a profile
lists every verb it grants, per feature.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable

# ---------------------------------------------------------------------------
# Classification — ordered, lowest to highest sensitivity
# ---------------------------------------------------------------------------
CLASSIFICATIONS: tuple[str, ...] = (
    "client_shareable", "internal", "confidential", "privileged", "highly_restricted",
)
_CLASS_RANK = {c: i for i, c in enumerate(CLASSIFICATIONS)}


def class_rank(tier: str | None) -> int:
    """Unknown tiers rank above everything: an unknown classification is never visible."""
    if tier is None:
        return _CLASS_RANK["internal"]
    return _CLASS_RANK.get(tier, len(CLASSIFICATIONS))


def at_most(tier: str | None, clearance: str | None) -> bool:
    return class_rank(tier) <= class_rank(clearance or "internal")


# ---------------------------------------------------------------------------
# Features — the CaseSpace surfaces a profile grants verbs on
# ---------------------------------------------------------------------------
FEATURES: tuple[str, ...] = (
    "matter",      # the matter record itself: overview, metadata, lifecycle
    "documents",
    "evidence",
    "strategy",    # strategy memos and privileged work product
    "drafting",
    "research",
    "tasks",
    "notes",
    "timeline",
    "calendar",
)

VERBS: tuple[str, ...] = (
    "view", "create", "edit", "delete", "comment", "suggest", "review", "approve",
    "finalize", "share", "export", "download", "assign", "classify", "archive", "restore",
)

#: Verbs that only read. A commercial restriction (an expired contract, a
#: reduced entitlement) blocks everything else and leaves these alone, so a
#: billing problem can never cost a firm access to work it already has.
READ_VERBS: frozenset[str] = frozenset({"view", "download", "export"})

#: Matter statuses that freeze the matter's contents: its documents, drafts and
#: sections stop accepting writes. `restore` is what lifts it.
FROZEN_MATTER_STATUSES: frozenset[str] = frozenset({"archived", "closed"})

#: Resource type -> (feature it lives in, default feature when the row does not say).
RESOURCE_TYPES: dict[str, str] = {
    "matter": "matter",
    "document": "documents",     # a document row carries its own feature (documents/evidence/strategy)
    "artifact": "drafting",
    "session": "research",
    "event": "calendar",
    "section": "matter",         # a matter metadata section; its feature is the section's
    "practice_item": "tasks",
    "comment": "drafting",
}

#: Matter metadata sections -> the feature that governs them.
SECTION_FEATURES: dict[str, str] = {
    "tasks": "tasks",
    "notes": "notes",
    "timeline": "timeline",
    "chronology": "timeline",
    "issues": "strategy",
    "key_facts": "matter",
    "filings": "documents",
    "orders": "documents",
    "citations": "research",
    "research": "research",
    "drafts": "drafting",
    "evidence": "evidence",
    "arguments": "strategy",
    "brief": "strategy",
    "evidence_map": "evidence",
    "contradictions": "evidence",
    "hearing_prep": "strategy",
    "saved_cases": "research",
    "saved_paragraphs": "research",
    "verification_report": "research",
    "tags": "matter",
    "shared_with": "matter",
    # CaseSpace (`casespace/`): what is recorded about the matter itself.
    "facts": "matter",
    "entities": "matter",
    "links": "matter",
    "hearings": "calendar",
    "gaps": "evidence",
    "authorities": "research",
}


def section_feature(name: str) -> str:
    """The feature governing a matter metadata section (unknown sections: the matter itself)."""
    return SECTION_FEATURES.get(name, "matter")

#: Document types that are evidence by nature (backfill default; a document can be reclassified).
EVIDENCE_DOCUMENT_TYPES = frozenset({"evidence", "exhibit", "statement", "fir", "chargesheet", "medical_report"})

# ---------------------------------------------------------------------------
# Organization capabilities — administration, never content
# ---------------------------------------------------------------------------
CAPABILITIES: tuple[str, ...] = (
    "org.manage",          # organization profile, closure
    "member.view",         # the member directory
    "member.manage",       # invite, change role, suspend
    "member.offboard",
    "role.manage",         # roles and permission profiles
    "team.manage",
    "grant.manage",        # explicit grants and denies
    "wall.manage",         # ethical walls
    "policy.manage",
    "audit.view",
    "access.review",       # who-can-access / what-can-this-user-access
    "share.manage",        # review and revoke any external share
    "export.create",       # organization-controlled export
    "ownership.transfer",
    "matter.create",
    "ops.view",            # redacted view of other people's jobs, queue health
)

#: Capabilities an organization owner always holds. The owner still gets no
#: content by capability alone — content comes from assignments and grants.
OWNER_CAPABILITIES: frozenset[str] = frozenset(CAPABILITIES)

# ---------------------------------------------------------------------------
# Platform (Madhav.ai team) capabilities
# ---------------------------------------------------------------------------
PLATFORM_CAPABILITIES: tuple[str, ...] = (
    "platform.corpus.review",     # approve/revert global corpus corrections
    "platform.settings.manage",   # external share durations and limits
    "platform.share.extend",      # extend an external share beyond its original expiry
    "platform.admin.view",        # database/embedding/search diagnostics
    "platform.commercial.manage",  # the plan catalogue, contracts, subscriptions, reconciliation
    "platform.provisioning.run",   # create and resume provisioning runs
    "platform.support.request",    # ask for scoped support access to a customer workspace
    "platform.support.approve",    # approve someone else's request (never your own)
    "platform.retention.manage",   # retention schedules and platform-side purges
)

#: Platform capabilities that change something, so they need the `admin`
#: platform role rather than `staff`. Reading diagnostics is for staff;
#: editing prices, provisioning customers and approving support access is not.
PLATFORM_ADMIN_CAPABILITIES: frozenset[str] = frozenset({
    "platform.settings.manage", "platform.commercial.manage", "platform.provisioning.run",
    "platform.support.approve", "platform.retention.manage",
})

# ---------------------------------------------------------------------------
# Allowances — the entitlement axis
# ---------------------------------------------------------------------------
#: What a plan allows a context to *use*, as opposed to what a role permits a
#: person to *do*. Deliberately NOT features: a feature is a CaseSpace surface
#: a permission profile grants verbs on, and `_features()` below defaults to
#: every feature, so adding one here would silently widen every default
#: profile. Corpus search and the AI surfaces have no resource rows of their
#: own, so this is the only axis that can gate them.
ALLOWANCES: tuple[str, ...] = (
    "corpus_search",      # /search/normal, /search/research
    "boolean_search",
    "rag_corpus",         # /rag/answer and the drafting evidence builder
    "research_presets",   # the nine Research Mode analyses
    "external_llm",       # sending anything to a provider outside this deployment
    "data_export",        # export.create, and the export verb on a resource
    "bulk_admin",         # bulk invitations, assignments, archival
    "api_access",         # service credentials (lifecycle only in this pass)
    "integrations",       # external connections (lifecycle only in this pass)
)


def is_allowance(name: str) -> bool:
    return name in ALLOWANCES

# ---------------------------------------------------------------------------
# Default profiles and roles, seeded into every new firm. Organizations edit
# them freely; nothing in the engine reads a role *name*.
# ---------------------------------------------------------------------------
_ALL_CONTENT = ("view", "create", "edit", "delete", "comment", "suggest", "download", "classify", "archive", "restore")
_WORKFLOW = ("review", "approve", "finalize")


def _features(verbs: Iterable[str], features: Iterable[str] = FEATURES) -> dict[str, list[str]]:
    return {f: sorted(set(verbs)) for f in features}


def _merge(*parts: dict[str, list[str]]) -> dict[str, list[str]]:
    out: dict[str, set[str]] = {}
    for part in parts:
        for feature, verbs in part.items():
            out.setdefault(feature, set()).update(verbs)
    return {f: sorted(v) for f, v in out.items()}


@dataclass(frozen=True)
class DefaultProfile:
    key: str
    name: str
    description: str
    rules: dict


DEFAULT_PROFILES: tuple[DefaultProfile, ...] = (
    DefaultProfile(
        "owner", "Organization Owner",
        "Full administration. Works on the matters they are assigned to.",
        {"matter_scope": "assigned", "clearance": "highly_restricted",
         "features": _features(_ALL_CONTENT + _WORKFLOW + ("share", "export", "assign")),
         "capabilities": sorted(OWNER_CAPABILITIES)},
    ),
    DefaultProfile(
        "admin", "Organization Admin",
        "Administers people, roles and policy. No matter content unless assigned.",
        {"matter_scope": "assigned", "clearance": "confidential",
         "features": _features(_ALL_CONTENT + ("assign",)),
         "capabilities": sorted(set(CAPABILITIES) - {"org.manage", "ownership.transfer"})},
    ),
    DefaultProfile(
        "partner", "Partner",
        "Full work on assigned matters, including approval and finalization.",
        {"matter_scope": "assigned", "clearance": "highly_restricted",
         "features": _features(_ALL_CONTENT + _WORKFLOW + ("share", "export", "assign")),
         "capabilities": ["member.view", "matter.create", "access.review"]},
    ),
    DefaultProfile(
        "senior_lawyer", "Senior Lawyer",
        "Broad work on assigned matters; reviews and approves; no export.",
        {"matter_scope": "assigned", "clearance": "privileged",
         "features": _features(_ALL_CONTENT + ("review", "approve", "share", "assign")),
         "capabilities": ["member.view", "matter.create"]},
    ),
    DefaultProfile(
        "junior_lawyer", "Junior Lawyer",
        "Research and drafting on assigned matters; no approval, strategy or export.",
        {"matter_scope": "assigned", "clearance": "confidential",
         "features": _merge(
             _features(("view", "create", "edit", "comment", "suggest", "download"),
                       ("matter", "documents", "drafting", "research", "tasks", "notes", "timeline", "calendar")),
             _features(("delete",), ("tasks", "notes", "calendar")),
             _features(("view", "comment"), ("evidence",)),
         ),
         "capabilities": ["member.view"]},
    ),
    DefaultProfile(
        "clerk", "Clerk",
        "Drafting and assigned documents on assigned matters.",
        {"matter_scope": "assigned", "clearance": "internal",
         "features": _merge(
             _features(("view", "create", "edit", "comment", "suggest"), ("drafting", "tasks")),
             _features(("delete",), ("tasks",)),
             _features(("view",), ("matter", "documents", "calendar")),
         ),
         "capabilities": ["member.view"]},
    ),
    DefaultProfile(
        "intern", "Intern",
        "Only what is assigned: drafting on assigned matters, nothing else by default.",
        {"matter_scope": "assigned", "clearance": "internal",
         "features": _merge(
             _features(("view", "edit", "comment", "suggest"), ("drafting",)),
             _features(("view",), ("matter", "tasks")),
         ),
         "capabilities": []},
    ),
    DefaultProfile(
        "researcher", "Researcher",
        "Research on assigned matters.",
        {"matter_scope": "assigned", "clearance": "internal",
         "features": _merge(
             _features(("view", "create", "edit", "comment"), ("research", "notes")),
             _features(("view",), ("matter", "documents")),
         ),
         "capabilities": ["member.view"]},
    ),
    DefaultProfile(
        "reviewer", "Reviewer",
        "Reviews and approves on assigned matters without editing.",
        {"matter_scope": "assigned", "clearance": "privileged",
         "features": _merge(
             _features(("view", "comment", "review", "approve"), ("drafting",)),
             _features(("view", "comment"), ("matter", "documents", "evidence", "research", "timeline")),
         ),
         "capabilities": ["member.view"]},
    ),
)

#: role key -> (display name, profile key). Owner and Admin are the
#: administrative roles every firm starts with.
DEFAULT_ROLES: tuple[tuple[str, str, str], ...] = (
    ("owner", "Organization Owner", "owner"),
    ("admin", "Organization Admin", "admin"),
    ("partner", "Partner", "partner"),
    ("senior_lawyer", "Senior Lawyer", "senior_lawyer"),
    ("junior_lawyer", "Junior Lawyer", "junior_lawyer"),
    ("clerk", "Clerk", "clerk"),
    ("intern", "Intern", "intern"),
    ("researcher", "Researcher", "researcher"),
    ("reviewer", "Reviewer", "reviewer"),
)

ASSIGNMENT_ROLES: tuple[str, ...] = ("responsible", "co_counsel", "reviewer", "researcher", "drafter", "observer")

#: What an organization policy starts as.
DEFAULT_POLICY: dict = {
    "export_enabled": True,
    "external_sharing_enabled": True,
    # Highest classification a resource may carry and still be shared externally.
    "external_share_max_classification": "client_shareable",
    "self_approval_allowed": False,
    "external_ai_allowed": False,
    # Notification previews name resources only up to this classification.
    "notification_preview_max_classification": "internal",
    "member_directory_visible": True,
    # A file someone attaches to a Study Mode question is theirs alone. An
    # organization that has to be able to review such files says so here; then
    # one can be viewed, and only viewed, by whoever its roles and grants let
    # view a document outside a matter.
    "study_material_reviewable": False,
}

#: The policy setting above, by name, for the engine.
STUDY_MATERIAL_POLICY = "study_material_reviewable"

#: Which administrative capability needs which plan allowance. A capability is
#: permission to administer; an allowance is what the customer bought. Both
#: must hold, and a capability the plan does not cover is refused as an
#: entitlement problem, not as a permission one — so the message can say so.
CAPABILITY_ALLOWANCES: dict[str, str] = {
    "export.create": "data_export",
}

#: Capabilities that keep working in a restricted (read-only or frozen)
#: context. A customer whose subscription lapsed must still be able to see
#: their audit trail, take their data out, and put their billing right.
CAPABILITIES_WHEN_RESTRICTED: frozenset[str] = frozenset({
    "export.create", "audit.view", "member.view", "access.review", "org.manage", "ops.view",
})

#: The administration provisioning performs on an organization that is still
#: being built. Deliberately no content verbs and no export: this is setup.
SETUP_CAPABILITIES: frozenset[str] = frozenset({
    "org.manage", "member.manage", "member.view", "role.manage", "team.manage", "policy.manage",
})

#: What an organization still allows in each of its own lifecycle states.
#:
#: `verbs`: the resource verbs that still answer. `None` means every verb the
#: rest of authorization allows; an empty set means none.
#: `capabilities`: the administration that still works — deliberately enough to
#: undo the state, read the audit trail and export, because an organization
#: whose owner cannot reactivate it or get its data out is a trap, not a state.
LIFECYCLE_ACCESS: dict[str, dict[str, frozenset[str] | None]] = {
    # Being built. No HTTP request can resolve into this context at all
    # (`context_is_usable` refuses it), so the only principal that ever appears
    # here is the one the provisioning service constructs internally. It needs
    # to be able to configure the organization — roles, teams, policy,
    # invitations — while it is still unusable. Content verbs stay refused.
    "provisioning": {"verbs": frozenset(), "capabilities": SETUP_CAPABILITIES},
    "provisioning_failed": {"verbs": frozenset(), "capabilities": SETUP_CAPABILITIES},
    "ready": {"verbs": None, "capabilities": None},
    "active": {"verbs": None, "capabilities": None},
    # An enforcement action: no content at all, but the owner can still see the
    # audit trail, export, and lift it.
    "suspended": {"verbs": frozenset(),
                  "capabilities": frozenset({"org.manage", "audit.view", "export.create", "member.view"})},
    # Closed by agreement, and reversible: the work stays readable and
    # exportable while it is wound down.
    "archived": {"verbs": READ_VERBS,
                 "capabilities": frozenset({"org.manage", "audit.view", "export.create", "member.view"})},
    # The end of the relationship. Still not a deletion — that is the retention
    # lifecycle's business, and a legal hold outranks it.
    "terminated": {"verbs": READ_VERBS,
                   "capabilities": frozenset({"audit.view", "export.create"})},
}


def entitled(plan_type: str | None, feature: str) -> bool:
    """Does this plan include this feature?

    The catalogue (`authz/plans.py`, stored in `plan_catalogue`) is the source
    of truth. A context's own entitlement can differ from its plan — an
    enterprise contract carries negotiated contents — so the engine reads
    `authz/entitlements.of(context)` rather than this; this is the plan-only
    view, for callers holding a plan code and nothing else.
    """
    from Backend.authz import entitlements

    return feature in entitlements.features_for(plan_type)


def validate_rules(rules: dict) -> dict:
    """Normalize a profile rules document, refusing anything the engine would not understand."""
    if not isinstance(rules, dict):
        raise ValueError("rules must be an object")
    scope = rules.get("matter_scope", "assigned")
    if scope not in ("assigned", "all", "none"):
        raise ValueError("matter_scope must be assigned, all or none")
    clearance = rules.get("clearance", "internal")
    if clearance not in CLASSIFICATIONS:
        raise ValueError(f"unknown clearance {clearance!r}")
    features = rules.get("features") or {}
    if not isinstance(features, dict):
        raise ValueError("features must be an object")
    clean_features: dict[str, list[str]] = {}
    for feature, verbs in features.items():
        if feature not in FEATURES:
            raise ValueError(f"unknown feature {feature!r}")
        bad = [v for v in verbs if v not in VERBS]
        if bad:
            raise ValueError(f"unknown verbs for {feature}: {bad}")
        clean_features[feature] = sorted(set(verbs))
    capabilities = rules.get("capabilities") or []
    bad_caps = [c for c in capabilities if c not in CAPABILITIES]
    if bad_caps:
        raise ValueError(f"unknown capabilities: {bad_caps}")
    return {"matter_scope": scope, "clearance": clearance, "features": clean_features,
            "capabilities": sorted(set(capabilities))}


def split_action(action: str) -> tuple[str, str]:
    """`draft.approve` -> ("artifact", "approve"). Aliases keep call sites readable."""
    resource_type, _, verb = action.partition(".")
    resource_type = {"draft": "artifact", "task": "section", "note": "section"}.get(resource_type, resource_type)
    if resource_type not in RESOURCE_TYPES or verb not in VERBS:
        raise ValueError(f"unknown action {action!r}")
    return resource_type, verb
