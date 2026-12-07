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
    # Client communication. Two capabilities, not one, because recording a
    # client's address and consent is a different act from sending them a legal
    # communication: a clerk may well do the first and not the second.
    "client.manage",       # record a client's contact details and their consent
    "client.message",      # send a client an update about their matter
    # Outbound webhooks. Administering where a firm's own automation listens is
    # firm administration, not matter work — the endpoint receives events from
    # every matter at once, so it is scoped to the organization and nothing
    # narrower. There is deliberately no `integration.connect`: nothing inbound
    # exists to connect, and naming one would imply otherwise.
    "integration.manage",
)

#: Capabilities an organization owner always holds. The owner still gets no
#: content by capability alone — content comes from assignments and grants.
OWNER_CAPABILITIES: frozenset[str] = frozenset(CAPABILITIES)

# ---------------------------------------------------------------------------
# Platform (Madhav.ai team) capabilities
# ---------------------------------------------------------------------------
#: The original nine. **Never rename one of these.** They are held by live
#: staff accounts and named in `PLATFORM_ADMIN_CAPABILITIES`, in the Command
#: Center's permission map and in the compliance register; renaming one
#: silently removes someone's access.
_PLATFORM_ORIGINAL: tuple[str, ...] = (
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

#: The Command Center's own capabilities, one per action a member of staff can
#: take. Granular on purpose: "suspend an account" and "read an account" are
#: different powers held by different people, and a single
#: `platform.admin.manage` would hand a support engineer the refund button.
#:
#: Shape is `platform.<domain>.<action>`, matching the nine above. Read actions
#: end `.read`; `platform.admin.view` keeps its older spelling because renaming
#: it would revoke live access.
_PLATFORM_COMMAND_CENTRE: tuple[str, ...] = (
    # -- People ------------------------------------------------------------
    "platform.users.read",            # the account directory, operational metadata only
    "platform.users.invite",
    "platform.users.update",          # the profile metadata staff may correct
    "platform.users.restrict",        # a limited, reasoned, time-bound restriction
    "platform.users.suspend",         # a full access restriction
    "platform.users.reactivate",
    "platform.users.revoke_sessions",

    # -- Organizations -----------------------------------------------------
    "platform.orgs.read",
    "platform.orgs.create",
    "platform.orgs.update",
    "platform.orgs.manage_members",
    "platform.orgs.manage_seats",
    # Suspending, archiving or terminating a customer's workspace. Separate
    # from `platform.orgs.update`, which corrects a name: one of them is a
    # typo and the other stops a firm working.
    "platform.orgs.lifecycle",
    "platform.orgs.transfer_ownership",

    # -- Who the staff are, and what they may borrow -----------------------
    "platform.staff.read",            # the internal administrator directory
    "platform.staff.manage",          # assign and remove platform roles
    "platform.approvals.decide",      # approve or reject someone else's request
    "platform.elevation.request",     # ask for a short-lived privilege

    # -- Product and capability registry -----------------------------------
    "platform.registry.read",
    "platform.registry.manage",       # products, domains, personas, capability lifecycle
    "platform.flags.read",
    "platform.flags.change",
    # Reading what a platform setting used to be, and who changed it. Separate
    # from `platform.settings.manage`, which is one of the original nine and
    # carries on role alone: a configuration history names retention windows,
    # grace periods and who shortened them, so reading it is worth a grant
    # even though changing a setting predates grants entirely.
    "platform.settings.read",

    # -- Commercial. `platform.commercial.manage` already covers the
    #    catalogue; a refund is separated because it needs two people.
    "platform.billing.read",
    "platform.refund.request",
    "platform.refund.approve",        # never your own, like support.approve
    # Giving a workspace free access for a while. Separate from
    # `platform.commercial.manage`, which is the price list: one of them
    # publishes what things cost and the other decides somebody will not pay it.
    "platform.grants.manage",

    # -- Operations --------------------------------------------------------
    "platform.incidents.read",
    "platform.incidents.manage",
    "platform.jobs.read",
    "platform.jobs.retry",
    "platform.cases.read",            # support cases
    "platform.cases.manage",

    # -- AI operations -----------------------------------------------------
    "platform.ai.read",
    "platform.ai.change",             # models, routing policy, fallbacks

    # -- Metering ----------------------------------------------------------
    "platform.usage.read",

    # -- Trust and governance ----------------------------------------------
    "platform.privacy.read",
    # Routine casework on a data-subject request: logging that somebody asked,
    # recording who they were shown to be, and noting what was done. All of it
    # has to be fast — the response clock starts when the person asks, and a
    # request nobody can log is a request nobody can answer.
    "platform.privacy.manage",
    # Closing one: fulfilled, refused or withdrawn. This is where the weight
    # is, so this is what carries the step-up and the second person. Fulfilling
    # an erasure is irreversible and refusing one is a decision somebody may
    # have to defend; everything before it is a record.
    "platform.privacy.decide",
    "platform.security.read",
    "platform.security.restrict",
    "platform.audit.read",
    "platform.audit.export",          # taking audit out is itself audited

    # -- Communications ----------------------------------------------------
    "platform.comms.read",
    "platform.comms.send",
    # Messaging a workspace and messaging every customer are different acts,
    # so they are different capabilities. A targeted announcement should stay
    # easy; one that goes out above `comms.approval_recipient_threshold`
    # recipients is irreversible and is read as the company speaking, and this
    # is the key that carries step-up and a second person for it.
    "platform.comms.broadcast",

    # -- Automation --------------------------------------------------------
    "platform.automation.read",
    "platform.automation.manage",
    "platform.automation.run",

    # -- Integrations ------------------------------------------------------
    "platform.integrations.read",
    "platform.integrations.manage",

    # -- Continuity --------------------------------------------------------
    "platform.backups.read",
    # Writing down that a copy was taken, or what the service promises.
    # Separate from `.verify` because recording a fact and attesting that a
    # restore worked are different weights: one is bookkeeping and the other
    # is the claim a recovery plan rests on.
    "platform.continuity.record",
    "platform.backups.verify",
)

PLATFORM_CAPABILITIES: tuple[str, ...] = _PLATFORM_ORIGINAL + _PLATFORM_COMMAND_CENTRE

#: Capabilities that need an explicit grant row, not just a platform role.
#:
#: This exists because of a measured mistake. `engine.authorize_capability`
#: grants a platform capability on *role alone*: `staff` gets every read,
#: `admin` gets everything. With nine capabilities that was a defensible
#: shorthand. The moment the vocabulary grew to fifty-seven it stopped being
#: one — adding the keys alone handed 48 new powers to every existing admin
#: and 19 to every existing staff account, including suspending accounts and
#: approving refunds. Nobody granted those. That is the opposite of
#: least privilege.
#:
#: So the nine originals keep working exactly as they do today — role is
#: enough, and no live account loses anything — while every Command Center
#: capability additionally requires a row in `platform_capability_grants`
#: saying who gave it and why.
#:
#: With the table absent the grant set is empty, so these capabilities are
#: refused. That is deliberate: unavailable authorization state fails closed
#: for privileged actions, and a deployment that has not applied
#: `platform_governance.sql` has no Command Center to authorize for.
PLATFORM_GRANTED_CAPABILITIES: frozenset[str] = frozenset(_PLATFORM_COMMAND_CENTRE)

#: Capability → its domain, the middle segment of the key. Useful for
#: filtering and for grouping a permission *editor*, where one row per
#: capability is the point.
#:
#: Not a navigation structure: there are 29 domains across 57 keys, and the
#: Command Center's menu has about eleven sections. The menu is declared on the
#: frontend in `lib/command-center-data.ts`, where each section names the
#: capabilities it needs — so a page cannot exist without a declared
#: permission, and the server stays the only thing that enforces one.
PLATFORM_CAPABILITY_DOMAINS: dict[str, str] = {
    c: c.split(".")[1] for c in PLATFORM_CAPABILITIES
}

#: Platform capabilities that change something, so they need the `admin`
#: platform role rather than `staff`. Reading diagnostics is for staff;
#: editing prices, provisioning customers and approving support access is not.
#:
#: Every capability that is not a read belongs here, computed rather than
#: listed: a new mutating capability that someone forgot to add to a hand-kept
#: set would be available to every member of staff, which is the wrong way for
#: that mistake to fail. The original five are named explicitly because their
#: spellings predate the `.read` convention.
_PLATFORM_READS: frozenset[str] = frozenset(
    {"platform.admin.view", "platform.support.request", "platform.elevation.request"}
    | {c for c in _PLATFORM_COMMAND_CENTRE if c.endswith(".read")}
)

#: The two original capabilities a member of staff holds that are *not* reads.
#: They are named here rather than computed because the computation would
#: promote them to admin, and promoting a capability revokes it from everyone
#: holding the `staff` role — a silent removal of live access. Reviewing a
#: corpus correction and extending a share are both staff work today and stay
#: staff work.
_PLATFORM_STAFF_LEGACY: frozenset[str] = frozenset({
    "platform.corpus.review", "platform.share.extend",
})

PLATFORM_ADMIN_CAPABILITIES: frozenset[str] = frozenset(
    c for c in PLATFORM_CAPABILITIES
    if c not in _PLATFORM_READS and c not in _PLATFORM_STAFF_LEGACY
)

#: Actions where the platform role is not enough on its own: the caller must
#: have proved who they are again, moments ago. Mirrors the step-up already
#: required to request support access.
PLATFORM_STEP_UP: frozenset[str] = frozenset({
    "platform.users.suspend", "platform.users.restrict", "platform.users.revoke_sessions",
    "platform.orgs.transfer_ownership", "platform.orgs.lifecycle",
    "platform.staff.manage", "platform.refund.approve", "platform.grants.manage",
    "platform.ai.change", "platform.security.restrict", "platform.privacy.decide",
    "platform.audit.export", "platform.backups.verify", "platform.integrations.manage",
    "platform.automation.run", "platform.comms.broadcast",
})

#: Actions a second, different person must approve through
#: `governance/approvals.py` before they take effect.
#:
#: **Three capabilities here need a second person and are deliberately absent,
#: because they are one half of a pair that already has one.**
#: `platform.support.request` is answered by `platform.support.approve` and
#: recorded in `support_grants`; `platform.refund.request` is answered by
#: `platform.refund.approve` and recorded in `billing_refunds`. Each of those
#: tables enforces the same no-self-decision rule three ways — in Python, in the
#: UPDATE's WHERE clause and in a table CHECK — and carries the domain facts a
#: generic approval payload could not: which payment, how much, how much is
#: left on it. Routing them through the generic engine as well would mean an
#: approval request to create an approval request.
#:
#: `platform.refund.request` was listed here when the vocabulary was written
#: ahead of its implementation, and `platform.support.request` was not. Removing
#: it makes the two consistent and takes nothing away: a refund still cannot
#: execute without a second, different person.
PLATFORM_NEEDS_APPROVAL: frozenset[str] = frozenset({
    # `platform.users.restrict` is deliberately **not** here. It suspends one
    # membership; suspending the whole account is what needs two people. Making
    # the narrower action the cheaper one is the point: if both needed an
    # approval, the quickest way to deal with a problem in one firm would be to
    # suspend the person's entire account, which is the wrong tool.
    "platform.users.suspend",
    "platform.orgs.transfer_ownership", "platform.orgs.lifecycle", "platform.staff.manage",
    # `platform.privacy.manage` is deliberately not here, and
    # `platform.privacy.decide` is. Logging that somebody asked, verifying who
    # they are and recording a step are casework against a running clock;
    # requiring a second person for each would mean the clock ran while two
    # people arranged to agree about a filing. Closing the request is the
    # irreversible half, and that is what two people decide.
    "platform.privacy.decide", "platform.ai.change",
    "platform.backups.verify", "platform.automation.run",
    # `platform.comms.send` is deliberately not here, and
    # `platform.comms.broadcast` is. A note to one workspace should not need two
    # people; a message to every customer cannot be recalled and is read as the
    # company speaking. The threshold between them is
    # `comms.approval_recipient_threshold`, a setting rather than a constant.
    "platform.comms.broadcast",
})

#: Capabilities that need a second, different person through a mechanism of
#: their own rather than through `governance/approvals.py`. Named so the
#: permission map and the Command Center can say "two people" about them
#: truthfully, and so a reader of `PLATFORM_NEEDS_APPROVAL` does not conclude
#: that these need only one.
PLATFORM_OWN_PAIR: dict[str, str] = {
    "platform.support.request": "support_grants, decided by platform.support.approve",
    "platform.refund.request": "billing_refunds, decided by platform.refund.approve",
}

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
    # ---- Client communication -------------------------------------------
    # Off until a workspace turns it on. A feature that messages a lawyer's
    # clients is not something to enable by upgrade note: the firm has to
    # record consent first, and that is a decision, not a default.
    "client_messaging_enabled": False,
    # Highest matter classification a client update may be sent about. The
    # lowest tier, matching `external_share_max_classification` — a matter the
    # firm has not marked client-shareable tells a client nothing.
    "client_message_max_classification": "client_shareable",
    # The cancellation window, in minutes. A saved date is held this long so a
    # lawyer can catch a mistyped one before the client is told.
    "client_message_hold_minutes": 5,
    # Per-event-type switches, `{event_type: bool}`. Absent means on, so adding
    # an event to the catalog does not silently disable it everywhere.
    "client_message_events": {},
    # ---- Outbound webhooks ----------------------------------------------
    # Highest matter classification that may appear in a webhook body. One
    # tier above the client's own ceiling by default: the receiver is the
    # firm's own automation rather than an outsider, so `internal` is
    # defensible -- but it is still a server Madhav.ai does not operate, so
    # `confidential` and above never leave this way.
    "webhook_max_classification": "internal",
}

#: The policy setting above, by name, for the engine.
STUDY_MATERIAL_POLICY = "study_material_reviewable"

#: Which administrative capability needs which plan allowance. A capability is
#: permission to administer; an allowance is what the customer bought. Both
#: must hold, and a capability the plan does not cover is refused as an
#: entitlement problem, not as a permission one — so the message can say so.
CAPABILITY_ALLOWANCES: dict[str, str] = {
    "export.create": "data_export",
    # Sending a client an update is outward communication, so it sits behind
    # the `integrations` allowance. Recording a contact and a consent does not
    # leave the deployment and is deliberately not gated: a firm must be able
    # to get its consent records in order before it buys the channel.
    "client.message": "integrations",
    # The webhook seam is the `integrations` allowance's first real occupant.
    # `product/catalog.py` has said for two releases that the allowance "exists
    # as a name in the entitlement vocabulary and nothing stands behind it";
    # this is what stands behind it.
    "integration.manage": "integrations",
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
