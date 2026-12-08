"""What this product consists of, and what proves each part of it exists.

    catalog.CAPABILITIES   one entry per thing the product can do
    catalog.PRODUCTS       the surfaces a person works in
    catalog.DOMAINS        the four professional ecosystems
    catalog.PERSONAS       who the surfaces were built for

This module is **data with no behaviour and no imports to speak of**. It is
read by `product/service.py`, which evaluates each entry's evidence against the
running deployment, and projected into `capability_registry` so the Command
Center can query it.

## Why every entry names its evidence

Both specifications open with the same instruction: do not assume a feature
exists because a document says so. A registry of lifecycle states typed in by
hand is exactly such a document — it says "available" because somebody once
believed it, and nothing ever disagrees with it.

So an entry does not assert a state. It names what would have to be true:

    Evidence("module",     "Backend.study.service")       the code is there
    Evidence("table",      "research_analyses")           the schema is applied
    Evidence("column",     "document_sources.preserved")  and up to date
    Evidence("allowance",  "corpus_search")               the plan axis knows it
    Evidence("config",     "enable_ocr")                  it is switched on
    Evidence("dependency", "ollama")                      and answering

`service.py` checks each one and reports which failed. A state nobody can
corroborate is not published as available, however the entry was written.

## What the absence of each kind of evidence means

The four kinds answer four different questions, so their absence means four
different things, and collapsing them would lose the distinction that matters
most to whoever is reading the screen:

    module / table / column / allowance  ->  not_implemented
        It is not built, or the schema that backs it has not been applied.
    config                               ->  disabled_by_policy
        It is built and deliberately switched off on this deployment.
    dependency                           ->  temporarily_unavailable
        It is built, switched on, and something it needs is not answering.

"Study Mode cannot answer because Ollama is down" and "Study Mode was never
built" look identical on a screen that only knows the word unavailable. One of
them is an incident and the other is a roadmap.

## The one rule that governs a state

**The effective state is the least available of what the code declares, what
its evidence supports, and what an administrator has decided.** Three inputs,
one comparison, and no way for any of them to overstate the others. That is
what `least()` is for, and `capability_registry`'s CHECK constraint holds the
administrator's half of it by refusing to store anything but a restriction.
"""
from __future__ import annotations

from dataclasses import dataclass

# ---------------------------------------------------------------------------
# Lifecycle states, ordered least to most available
# ---------------------------------------------------------------------------
#: The order is the whole mechanism, so it is worth saying why it reads as it
#: does. `retired` is gone and `not_implemented` was never there. `proposed`
#: means agreed to build; `scaffold_only` means something real exists that is
#: not yet usable work. `disabled_by_policy` is built and off until a person
#: decides otherwise; `temporarily_unavailable` is built, on, and will come
#: back by itself. `deprecated` works today and is going away. `available`
#: works.
STATES: tuple[str, ...] = (
    "retired",
    "not_implemented",
    "proposed",
    "scaffold_only",
    "disabled_by_policy",
    "temporarily_unavailable",
    "deprecated",
    "available",
)
_RANK = {state: index for index, state in enumerate(STATES)}

#: The states an administrator may set. Mirrors the CHECK constraint on
#: `capability_registry.admin_state`, because there must be no way — through
#: the API, a script or psql — to declare something implemented.
ADMIN_STATES: frozenset[str] = frozenset({
    "available", "disabled_by_policy", "deprecated", "retired",
})

#: What the absence of each kind of evidence means. See the module docstring.
ABSENCE: dict[str, str] = {
    "module": "not_implemented",
    "table": "not_implemented",
    "column": "not_implemented",
    "allowance": "not_implemented",
    "config": "disabled_by_policy",
    "dependency": "temporarily_unavailable",
}


def rank(state: str | None) -> int:
    """How available a state is. An unknown state ranks lowest, so a value
    written by something that did not know the vocabulary never reads as
    working."""
    return _RANK.get(state or "", 0)


def least(*states: str | None) -> str:
    """The least available of the given states. The registry's one rule."""
    known = [s for s in states if s]
    if not known:
        return "not_implemented"
    return min(known, key=rank)


@dataclass(frozen=True)
class Evidence:
    kind: str
    name: str

    def __str__(self) -> str:
        return f"{self.kind}:{self.name}"


def module(name: str) -> Evidence:
    return Evidence("module", name)


def table(name: str) -> Evidence:
    return Evidence("table", name)


def column(name: str) -> Evidence:
    return Evidence("column", name)


def allowance(name: str) -> Evidence:
    return Evidence("allowance", name)


def config(name: str) -> Evidence:
    return Evidence("config", name)


def dependency(name: str) -> Evidence:
    return Evidence("dependency", name)


@dataclass(frozen=True)
class Capability:
    key: str
    name: str
    product: str
    summary: str
    declared: str = "available"
    evidence: tuple[Evidence, ...] = ()
    depends_on: tuple[str, ...] = ()
    domains: tuple[str, ...] = ("legal",)
    #: Said to a reader when the capability is not available. Written here so
    #: the sentence is the same on every surface, and so it can be honest about
    #: a thing that is genuinely not built rather than hinting at a date.
    note: str = ""


@dataclass(frozen=True)
class Product:
    key: str
    name: str
    summary: str
    audience: str = "customer"
    domains: tuple[str, ...] = ("legal",)
    order: int = 100


@dataclass(frozen=True)
class Domain:
    key: str
    name: str
    summary: str
    declared: str = "available"
    evidence: tuple[Evidence, ...] = ()
    order: int = 100
    note: str = ""


@dataclass(frozen=True)
class Persona:
    key: str
    name: str
    summary: str
    domain: str
    order: int = 100


# ---------------------------------------------------------------------------
# The four professional ecosystems
# ---------------------------------------------------------------------------
#: Legal and Education are real surfaces people work in today. Corporate and
#: Chartered Accountancy are `scaffold_only`, which is a precise claim and not
#: a softer word for absent: an organization can be *classified* as either
#: (`organization_profiles.sector` accepts both) and that is all. No module,
#: route, document type or workflow exists for either, which the capability
#: entries below record one by one.
#:
#: Their evidence is the profiles table, so a deployment that has not applied
#: `schema/organization_profiles.sql` reports them as not implemented rather
#: than as a scaffold it does not have.
DOMAINS: tuple[Domain, ...] = (
    Domain("legal", "Legal",
           "Advocates, chambers and law firms. Supreme Court research, matters, "
           "drafting and the court-facing document engine.",
           evidence=(module("Backend.casespace.router"), module("Backend.search.search_router")),
           order=10),
    Domain("education", "Education",
           "Students and faculty. Study Mode answers questions about the law and "
           "says where each part of an answer came from.",
           evidence=(module("Backend.study.service"),),
           order=20),
    Domain("corporate", "Corporate",
           "In-house legal and compliance teams.",
           declared="scaffold_only",
           evidence=(table("organization_profiles"),),
           note="An organization can be classified as corporate and nothing more. "
                "No corporate module, document type or workflow exists.",
           order=30),
    Domain("ca", "Chartered Accountancy",
           "CA firms: audit, tax and statutory compliance work.",
           declared="scaffold_only",
           evidence=(table("organization_profiles"),),
           note="An organization can be classified as a CA firm and nothing more. "
                "No accounting, audit or tax module exists.",
           order=40),
)

# ---------------------------------------------------------------------------
# Products
# ---------------------------------------------------------------------------
PRODUCTS: tuple[Product, ...] = (
    Product("database_search", "Database Search",
            "Keyword search over the Supreme Court corpus, with the four real facet axes.",
            order=10),
    Product("boolean_search", "Boolean Search",
            "Operator-based search for a drafted query.", order=20),
    Product("research_mode", "Research Mode",
            "Search, case intelligence, the research archive and the metadata review queue.",
            order=30),
    Product("workspace", "Private Workspace",
            "A firm's matters: what each one knows, its documents, its record and its research.",
            order=40),
    Product("drafting", "Drafting Studio",
            "Authoring court documents, in the studio and inside a matter.", order=50),
    Product("study", "Study Mode",
            "Explaining the law, with every part of an answer marked for where it came from.",
            domains=("education",), order=60),
    Product("documents", "Documents",
            "Uploading, reading and classifying a matter's files.", order=70),
    Product("sharing", "External sharing",
            "Sending one document or draft to someone outside the firm, for a limited time.",
            order=80),
    Product("exports", "Exports",
            "Taking a copy of work out, as a durable scoped job.",
            domains=("legal", "education"), order=90),
    Product("commercial", "Plans and billing",
            "The plan catalogue, subscriptions, seats and entitlements.",
            domains=("legal", "education"), order=100),
    Product("infrastructure", "Model and infrastructure",
            "The model, the embeddings, the probes and the record of what produced what.",
            audience="internal", domains=("legal", "education"), order=105),
    Product("command_center", "Command Center",
            "The Madhav.ai team's own control plane.", audience="internal",
            domains=("legal", "education", "corporate", "ca"), order=110),
    Product("provisioning", "Provisioning",
            "Creating and resuming an enterprise or self-serve setup run.",
            audience="internal", order=120),
    Product("support_access", "Support access",
            "Scoped, expiring, two-person-approved access to a customer workspace.",
            audience="internal", order=130),
)

# ---------------------------------------------------------------------------
# Personas
# ---------------------------------------------------------------------------
#: Descriptive only. Nothing in `authz/` reads this list, and nothing may: a
#: persona says who a surface was built for, and a permission says who may use
#: it. `status` is derived from the domain's own state in `service.py`, so a
#: persona in an unbuilt ecosystem reads as planned without anyone maintaining
#: a second flag.
PERSONAS: tuple[Persona, ...] = (
    Persona("advocate", "Advocate",
            "Practises in court. Researches, drafts and runs matters.", "legal", 10),
    Persona("firm_partner", "Firm partner",
            "Runs a practice. Administers people, roles and the firm's work.", "legal", 20),
    Persona("associate", "Associate",
            "Works on matters assigned to them.", "legal", 30),
    Persona("paralegal", "Paralegal or clerk",
            "Files, documents and the record of a matter.", "legal", 40),
    Persona("in_house_counsel", "In-house counsel",
            "Legal work inside a company.", "corporate", 50),
    Persona("compliance_officer", "Compliance officer",
            "Statutory and regulatory obligations inside a company.", "corporate", 60),
    Persona("chartered_accountant", "Chartered accountant",
            "Audit, tax and statutory compliance practice.", "ca", 70),
    Persona("article_assistant", "Article assistant",
            "Training in a CA firm.", "ca", 80),
    Persona("student", "Student",
            "Reads and studies the law. Asks Study Mode questions.", "education", 90),
    Persona("faculty", "Faculty",
            "Teaches the law.", "education", 100),
)

# ---------------------------------------------------------------------------
# Capabilities
# ---------------------------------------------------------------------------
# One entry per thing the product can do. Grouped by product, and written
# against `Backend/README.md`'s own "Not built" and "Recorded but not enforced"
# sections rather than against an intention — if the README says a thing does
# not exist, the entry here says `not_implemented` and names why.
CAPABILITIES: tuple[Capability, ...] = (
    # -- Database Search ---------------------------------------------------
    Capability(
        "search.database", "Keyword search", "database_search",
        "Ranked keyword search over the Supreme Court judgment corpus.",
        evidence=(module("Backend.search.search_router"), allowance("corpus_search")),
    ),
    Capability(
        "search.facets", "Corpus filters", "database_search",
        "Filtering by court, year, Act and section.",
        evidence=(module("Backend.traditional.service"),),
    ),
    Capability(
        "search.judge_subject_filters", "Judge and subject filters", "database_search",
        "Narrowing a search by the bench or by subject matter.",
        declared="not_implemented",
        note="Measured, not assumed: the corpus carries no subject on any row, and its "
             "judge column holds stringified dictionaries rather than names on a small "
             "fraction of rows. A filter over either could never match. Fixing it belongs "
             "to the corpus ingest project, which is not in this repository.",
    ),
    Capability(
        "search.semantic", "Semantic retrieval", "database_search",
        "Vector retrieval over the corpus's stored embeddings.",
        evidence=(module("Backend.retrieval.embedder"), config("enable_embeddings"),
                  dependency("pgvector")),
    ),

    # -- Boolean Search ----------------------------------------------------
    Capability(
        "search.boolean", "Boolean search", "boolean_search",
        "Operator-based search with proximity and phrase terms.",
        evidence=(module("Backend.boolean.router"), allowance("boolean_search")),
    ),

    # -- Research Mode -----------------------------------------------------
    Capability(
        "research.search", "Research search", "research_mode",
        "The paged, ranked research search over judgments.",
        evidence=(module("Backend.search.research_search_service"), allowance("corpus_search")),
    ),
    Capability(
        "research.case_intelligence", "Case intelligence", "research_mode",
        "The nine per-judgment analyses.",
        evidence=(module("Backend.research.presets"), allowance("research_presets")),
        depends_on=("ai.generation",),
    ),
    Capability(
        "research.answers", "Answers with citations", "research_mode",
        "An answer assembled from retrieved passages, with its citations verified against them.",
        evidence=(module("Backend.rag.router"), allowance("rag_corpus")),
        depends_on=("ai.generation",),
    ),
    Capability(
        "research.archive", "Research archive", "research_mode",
        "Research once, reuse many: versioned analyses with staleness derived on read.",
        evidence=(module("Backend.research.archive"), table("research_analyses")),
    ),
    Capability(
        "research.metadata_healing", "Metadata review", "research_mode",
        "Proposed corpus corrections, reviewed by a person before they apply.",
        evidence=(module("Backend.healing.router"),),
    ),
    Capability(
        "research.web_sources", "Web research", "research_mode",
        "Searching sources outside the corpus.",
        declared="scaffold_only",
        evidence=(module("Backend.casespace.research.web.provider"),),
        note="The provider interface, the sanitiser, the audit trail and the result classes "
             "exist and are tested against a provider that lives only in the test suite. No "
             "real adapter is written and none is configured, so the surface reports itself off.",
    ),
    Capability(
        "research.monitoring", "Scheduled research monitoring", "research_mode",
        "Re-running a matter's research on a timer and raising what changed.",
        declared="not_implemented",
        note="The freshness check runs when a person asks for it. Nothing runs it on a "
             "schedule and no notification is raised by itself, so nothing here may be "
             "presented as an alert.",
    ),
    Capability(
        "research.statistics", "Judicial statistics", "research_mode",
        "Outcome analysis, bench statistics and authority rankings.",
        declared="not_implemented",
        note="The corpus records no outcome or bench to count. Computing one would be "
             "inventing it.",
    ),

    # -- Private Workspace -------------------------------------------------
    Capability(
        "workspace.matters", "Matters", "workspace",
        "A matter, its people, its assignments and its lifecycle.",
        evidence=(module("Backend.casespace.router"),),
    ),
    Capability(
        "workspace.context", "What the matter knows", "workspace",
        "Sourced, statused case details, with conflicts shown rather than resolved silently.",
        evidence=(module("Backend.casespace.context"),),
    ),
    Capability(
        "workspace.record", "The record", "workspace",
        "Hearings, orders, issues, contradictions, gaps, authorities, arguments and evidence.",
        evidence=(module("Backend.casespace.records"),),
    ),
    Capability(
        "workspace.research", "Research in a matter", "workspace",
        "A matter's own research: questions, positions, authorities and the trail.",
        evidence=(module("Backend.casespace.research.planning"),),
        depends_on=("research.search",),
    ),
    Capability(
        "workspace.deep_research", "Deep research", "workspace",
        "A long background run that assembles a structured research brief.",
        evidence=(module("Backend.casespace.research.deep"),),
        depends_on=("ai.generation",),
    ),
    Capability(
        "workspace.treatment", "Treatment and precedent", "workspace",
        "How later judgments have treated an authority, derived and never stated as good law.",
        evidence=(module("Backend.precedent.service"), table("authority_treatments")),
    ),

    # -- Documents ---------------------------------------------------------
    Capability(
        "documents.upload", "Uploading documents", "documents",
        "Taking a file in, inspecting the archive, classifying and chunking it.",
        evidence=(module("Backend.documents.router"),),
    ),
    Capability(
        "documents.ocr", "Reading scanned pages", "documents",
        "Text from a page that is an image.",
        evidence=(module("Backend.documents.ocr"), config("enable_ocr"), dependency("ocr")),
        note="No OCR engine is installed on this deployment, so a scanned page reports that "
             "it could not be read rather than returning empty text as if it had been.",
    ),

    # -- Drafting ----------------------------------------------------------
    Capability(
        "drafting.generate", "Writing a draft", "drafting",
        "Generating a court document from a template, the drafter's inputs and a matter's record.",
        evidence=(module("Backend.drafting.drafting_router"),),
        depends_on=("ai.generation",),
    ),
    Capability(
        "drafting.format_profiles", "Document format", "drafting",
        "One answer to what a document is: page, margins, typeface and styles, resolved per document.",
        evidence=(module("Backend.format_profiles.service"), table("format_profiles")),
        note="Needs schema/document_format.sql. The feature detects this itself and falls back to "
             "the house profile, so documents still have one answer about their page — but a "
             "firm's own template cannot be stored until the file is applied.",
    ),
    Capability(
        "drafting.word_roundtrip", "Word round trip", "drafting",
        "Opening a .docx as a draft and exporting it by patching the original package.",
        evidence=(module("Backend.drafting.docmodel.docx_import"), table("document_sources"),
                  column("document_sources.preserved")),
        depends_on=("drafting.format_profiles",),
        note="Needs schema/document_format.sql, including its `preserved` column. Until it is "
             "applied an import reports that it cannot keep the original and a full-fidelity "
             "export answers 501 with a reason.",
    ),
    Capability(
        "drafting.authorities", "Table of authorities", "drafting",
        "The cases, statutes and articles a draft relies on, read from its own words.",
        evidence=(module("Backend.drafting.docmodel.authorities"),),
    ),
    Capability(
        "drafting.pdf", "PDF export", "drafting",
        "Rendering a draft to PDF at its resolved page setup.",
        evidence=(module("Backend.drafting.pdf_export"), dependency("weasyprint")),
    ),
    Capability(
        "drafting.court_format", "Court-prescribed formats", "drafting",
        "A particular court's own prescribed filing format.",
        declared="not_implemented",
        note="No court's prescribed format has been verified, so every resolution reports low "
             "confidence and carries a warning saying no court format was found. A firm's own "
             "uploaded template is professional precedent, which is not a court speaking.",
    ),

    # -- Study Mode --------------------------------------------------------
    Capability(
        "study.answers", "Study answers", "study",
        "An explanation in typed blocks, each marked with where it came from.",
        evidence=(module("Backend.study.service"),),
        depends_on=("ai.generation",), domains=("education",),
    ),
    Capability(
        "study.material", "A reader's own material", "study",
        "Pasted text or one attached file, private to whoever attached it.",
        evidence=(module("Backend.study.material"),), domains=("education",),
    ),
    Capability(
        "study.figures", "Figures and interactives", "study",
        "A diagram computed from the model's data, or a sandboxed interactive it wrote.",
        evidence=(module("Backend.study.artifacts"),), domains=("education",),
    ),
    Capability(
        "study.practice_grading", "Grading a practice answer", "study",
        "Marking what a student wrote against what the law says.",
        declared="not_implemented", domains=("education",),
        note="Practice reveals a model answer. Nothing grades a typed one, and a score here "
             "would be a judgment the system cannot support.",
    ),
    Capability(
        "study.translation", "Translation", "study",
        "Translating an existing answer or judgment.",
        declared="not_implemented", domains=("education",),
        note="Nothing translates existing text. Drafting separately accepts several output "
             "languages at generation time, which is a different thing.",
    ),

    # -- The model and its infrastructure ----------------------------------
    Capability(
        "ai.generation", "Local model generation", "infrastructure",
        "Generation on the model running beside this deployment.",
        evidence=(module("Backend.llm.adapter"), dependency("ollama")),
        domains=("legal", "education"),
    ),
    Capability(
        "ai.external_providers", "External model providers", "infrastructure",
        "Sending content to a model outside this deployment.",
        evidence=(allowance("external_llm"), config("external_llm_enabled")),
        domains=("legal", "education"),
        note="Off on this deployment. A refusal that says content is not sent to an external "
             "model is a decision, to be shown as written rather than as an outage.",
    ),
    Capability(
        "ai.provenance", "Where an answer came from", "infrastructure",
        "Recording which model and prompt produced each piece of generated text.",
        evidence=(table("ai_provenance"),), domains=("legal", "education"),
    ),

    # -- Sharing, exports, commercial --------------------------------------
    Capability(
        "sharing.external", "External shares", "sharing",
        "One document or draft, to one address, for a limited time, behind a code.",
        evidence=(module("Backend.sharing.external"), table("resource_shares")),
    ),
    Capability(
        "exports.jobs", "Scoped exports", "exports",
        "A durable export job that carries only what the asker could already read.",
        evidence=(module("Backend.exports.service"), table("export_jobs"), allowance("data_export")),
        domains=("legal", "education"),
    ),
    Capability(
        "commercial.plans", "Plan catalogue", "commercial",
        "Versioned plans, their limits and their allowances.",
        evidence=(module("Backend.authz.plans"), table("plan_catalogue")),
        domains=("legal", "education"),
    ),
    Capability(
        "commercial.subscriptions", "Subscriptions", "commercial",
        "What a workspace is on, and what that entitles it to.",
        evidence=(module("Backend.billing.service"), table("billing_subscriptions")),
        domains=("legal", "education"),
    ),
    Capability(
        "commercial.payments", "Online payment", "commercial",
        "Taking a payment through the configured provider, with signed webhooks.",
        evidence=(module("Backend.billing.razorpay_client"), config("razorpay_enabled")),
        depends_on=("commercial.subscriptions",), domains=("legal", "education"),
        note="The provider is behind an interface and is not enabled here, so the deployment "
             "runs on the test provider. No payment callback has ever granted access: access "
             "changes only when a signed webhook arrives.",
    ),
    Capability(
        "commercial.refunds", "Refunds", "commercial",
        "Returning money, asked for by one person and approved by another.",
        evidence=(module("Backend.commercial.refunds"), table("billing_refunds")),
        depends_on=("commercial.payments",), domains=("legal", "education"),
        note="Needs schema/platform_commercial.sql. The money itself moves through whichever "
             "provider is configured, so on a deployment running the development provider a "
             "refund is recorded in test mode and says so on every row.",
    ),
    Capability(
        "commercial.complimentary_grants", "Complimentary access", "commercial",
        "Free access to a plan for a bounded period, with the previous plan restored when it ends.",
        evidence=(module("Backend.commercial.grants"), table("complimentary_grants")),
        depends_on=("commercial.plans",), domains=("legal", "education"),
        note="Needs schema/platform_commercial.sql.",
    ),
    Capability(
        "commercial.reconciliation", "Provider reconciliation", "commercial",
        "Re-reading every live subscription from the provider and applying the difference through "
        "the same path the webhook uses.",
        evidence=(module("Backend.billing.reconcile"), table("billing_events")),
        depends_on=("commercial.subscriptions",), domains=("legal", "education"),
    ),
    Capability(
        "commercial.seats", "Seats", "commercial",
        "Transactional seat counting, with pending invitations holding a seat.",
        evidence=(module("Backend.authz.seats"),), domains=("legal", "education"),
    ),
    Capability(
        "commercial.storage_limit", "Storage limits", "commercial",
        "Refusing an upload because a workspace is over its storage allowance.",
        declared="not_implemented", domains=("legal", "education"),
        note="The limit is stored and reported, and nothing enforces it. Every other limit "
             "and allowance is enforced on the server.",
    ),

    # -- Internal surfaces -------------------------------------------------
    Capability(
        "platform.governance", "Staff governance", "command_center",
        "Platform roles, capability grants, approvals, elevations and step-up.",
        evidence=(table("platform_capability_grants"), table("approval_requests"),
                  table("step_up_events")),
        domains=("legal", "education", "corporate", "ca"),
        note="Needs schema/platform_governance.sql. Until it is applied the Command Center's "
             "capabilities are refused, which is the safe direction.",
    ),
    Capability(
        "platform.directory", "People and organizations", "command_center",
        "The staff directory of accounts and workspaces, and the account, membership, seat, "
        "classification and lifecycle actions on them.",
        evidence=(module("Backend.directory.people"), module("Backend.directory.orgs"),
                  module("Backend.governance.sensitive")),
        depends_on=("platform.governance",),
        domains=("legal", "education", "corporate", "ca"),
        note="The account and membership actions work without the governance schema — they are "
             "enforced by the engine's own account and membership checks — but step-up and approval "
             "cannot be recorded until it is applied, and the capabilities themselves are refused "
             "without a grant.",
    ),
    Capability(
        "platform.privacy_requests", "Privacy requests", "command_center",
        "A data-subject request as a tracked obligation: who asked, on what date, with a clock "
        "running, and what was done about it.",
        evidence=(module("Backend.trust.privacy"), table("privacy_requests")),
        domains=("legal", "education", "corporate", "ca"),
        note="The work that answers a request already exists and is not repeated: scoped exports, "
             "account export, and deletion across every store. What this adds is the record of the "
             "obligation. The response deadline is a configured setting, not a statutory period — "
             "this repository does not state what the law allows.",
    ),
    Capability(
        "platform.announcements", "Announcements", "command_center",
        "A message from Madhav.ai to an audience of customers, in-app and by email, with a "
        "per-recipient record of what happened to it.",
        evidence=(module("Backend.comms.announcements"), table("announcements"),
                  table("announcement_recipients")),
        domains=("legal", "education", "corporate", "ca"),
        note="Delivery evidence stops where SMTP's knowledge stops: queued, sent and failed are "
             "facts; delivered, bounced, complained, opened and clicked are not knowable from "
             "this provider and are reported as unavailable rather than as zero. An audience is "
             "chosen from platform facts — organization, sector, type, role, plan — never from "
             "anything inside a workspace. Above a configured recipient threshold, sending needs "
             "`platform.comms.broadcast`, which carries step-up and a second person.",
    ),
    Capability(
        "platform.message_templates", "Message templates", "command_center",
        "Reusable announcement text, every version kept — and the transactional text shown as a "
        "read-only catalogue.",
        evidence=(module("Backend.comms.templates"), table("message_templates"),
                  table("message_template_versions")),
        domains=("legal", "education", "corporate", "ca"),
        note="Only announcement text is editable. An invitation, a verification code and a "
             "security notice are composed in code, because the body of a security notice is part "
             "of a security guarantee and the wording of an invitation is part of a sign-in flow. "
             "Placeholders are a fixed list checked when a version is saved, and filling one is "
             "name substitution — nothing is evaluated, so a template cannot become a language.",
    ),
    Capability(
        "platform.automation_record", "Automation", "command_center",
        "The fourteen maintenance steps the clock runs: when each last ran, what it returned, "
        "what is late or failing, and one control to turn a step off.",
        evidence=(module("Backend.automation.service"), table("automation_runs"),
                  table("automation_controls")),
        domains=("legal", "education", "corporate", "ca"),
        note="There is no automation engine and there will not be one: a step is a function in "
             "`orchestration/maintenance.py`, declared in code and reviewed like any other code. "
             "No schedule expression, no condition language, no action language — a rule engine "
             "authored from an admin screen is arbitrary code execution under another name. What "
             "was actually missing was the record: `run_once()` returned its summary to the "
             "caller and persisted nothing, so a step that failed reached a log file and no "
             "screen.",
    ),
    Capability(
        "platform.security_monitoring", "Security monitoring", "command_center",
        "Detectors over the audit stream: mass exports, repeated refusals at an access boundary, "
        "and unusual volumes sent to an external model.",
        declared="scaffold_only",
        evidence=(module("Backend.trust.security"), table("audit_events")),
        domains=("legal", "education", "corporate", "ca"),
        note="Three monitoring controls in the compliance register say the events are audited and "
             "nothing looks at them. Something looks now — but nothing pages anybody, because a "
             "paging channel is not in this repository. Those controls are partly closed, not "
             "closed, and every response says so.",
    ),
    Capability(
        "platform.audit_assurance", "Audit assurance", "command_center",
        "Recomputing every tenant's hash chain, the platform's own event record, and the "
        "compliance evidence bundle.",
        evidence=(module("Backend.trust.audit"), module("Backend.trust.evidence"),
                  table("audit_events")),
        depends_on=("platform.audit_chain",),
        domains=("legal", "education", "corporate", "ca"),
        note="Verification reads no audit content out: it recomputes the hashes and answers "
             "whether the chain holds. There is deliberately no route that returns a customer's "
             "audit rows — reaching those needs an approved support grant.",
    ),
    Capability(
        "platform.operations", "Operations", "command_center",
        "What is failing across every tenant, incidents from noticing to resolved, and support "
        "cases.",
        evidence=(module("Backend.operations.jobs"), module("Backend.operations.incidents"),
                  table("incidents"), table("support_cases")),
        domains=("legal", "education", "corporate", "ca"),
        note="Needs schema/platform_operations.sql for incidents and cases. The job and dependency "
             "views work without it, because they read tables the orchestration layer already "
             "maintains.",
    ),
    Capability(
        "platform.integrations", "Integrations and service credentials", "command_center",
        "Outward connections, API credentials that can act on a workspace, and webhook delivery.",
        # ⚠️ Was `declared="partial"`, which is not a state. `partial` is in
        # neither `STATES` nor the `capability_declared_state` CHECK on
        # `schema/platform_registry.sql:151`, so it broke two things at once:
        # `rank()` returns 0 for an unknown state — *below* `not_implemented` —
        # so the catalogue reported a shipped, working feature as the least
        # available thing in the system; and the `registry` convergence step
        # would violate that CHECK the moment anyone applied the schema file.
        # `scaffold_only` is the house answer for a capability one half of
        # which is genuinely real: `platform.continuity` is the same shape and
        # opens its note with "The objectives half is real". `available` would
        # overclaim, because this capability's own one-line description names
        # API credentials that do not exist.
        declared="scaffold_only",
        domains=("legal", "education", "corporate", "ca"),
        note="**The outbound half is real and in use; the state describes the capability as a "
             "whole.** Outbound webhook delivery is built (`webhooks/`, `schema/webhooks.sql`): a firm "
             "registers an https endpoint, subscribes it to event types, and receives a "
             "HMAC-SHA256 signed POST per event, with replay protection, backoff, a delivery "
             "history and per-endpoint secret rotation. `integration.manage` is the capability "
             "and `integrations` the allowance behind it.\n\n"
             "**Nothing inbound is built, and that is the design rather than the unfinished "
             "half.** There is no API credential that can act on a workspace and no route that "
             "accepts one: a credential that can act on a customer's workspace is an "
             "authentication surface of its own — scoping, revocation, rate limiting and a "
             "verification path — and half of one would be worse than none. A firm automating "
             "against Madhav.ai receives events; it does not reach back in. The `api_access` "
             "allowance is still a name with nothing behind it.",
    ),
    Capability(
        "platform.runbooks", "Runbooks and internal tasks", "command_center",
        "Written procedures for an incident, and a task list for the staff.",
        declared="not_implemented",
        domains=("legal", "education", "corporate", "ca"),
        note="Deliberately not built. A document store and a to-do list are both real things to "
             "want and neither is operations tooling; building them here would be a wiki and a "
             "task board with a Command Center page in front of them.",
    ),
    Capability(
        "platform.registry", "Product registry", "command_center",
        "This registry: products, ecosystems, personas, capability states and feature flags.",
        evidence=(table("capability_registry"), table("feature_flags")),
        domains=("legal", "education", "corporate", "ca"),
    ),
    Capability(
        "platform.provisioning", "Provisioning runs", "provisioning",
        "Creating and resuming a setup run, step by step and resumable.",
        evidence=(module("Backend.provisioning.service"), table("provisioning_runs")),
        domains=("legal", "education"),
    ),
    Capability(
        "platform.enterprise_import", "Enterprise data import", "provisioning",
        "Importing a firm's existing matters and documents during setup.",
        declared="not_implemented", domains=("legal",),
        note="Provisioning records that an import was requested and imports nothing.",
    ),
    Capability(
        "platform.support_access", "Support access", "support_access",
        "Scoped, reasoned, expiring access to a customer workspace, approved by a second person.",
        evidence=(module("Backend.support.service"), table("support_grants"),
                  table("support_access_events")),
        domains=("legal", "education"),
    ),
    Capability(
        "platform.deletion", "Deletion across every store", "command_center",
        "Resumable deletion with one recorded step per store, and tombstones.",
        evidence=(module("Backend.retention.deletion"), table("deletion_requests"),
                  table("purge_tombstones")),
        domains=("legal", "education"),
    ),
    Capability(
        "platform.audit_chain", "Tamper-evident audit", "command_center",
        "Hash-chained audit events, append-only by trigger, verifiable end to end.",
        evidence=(table("audit_events"),),
        domains=("legal", "education", "corporate", "ca"),
    ),
    Capability(
        "platform.email", "Email delivery", "command_center",
        "Sending a message and recording what happened to it.",
        evidence=(module("Backend.messaging.outbox"), table("outbound_messages")),
        domains=("legal", "education"),
        note="The provider reports no callbacks, so the only truthful states are queued, sent "
             "and failed. Delivered, bounced and complained are not knowable from here and are "
             "never shown as if they were.",
    ),
    Capability(
        "platform.continuity", "Objectives and the backup register", "command_center",
        "Service objectives measured against real job records, and a register of backups and "
        "restore tests.",
        declared="scaffold_only",
        evidence=(module("Backend.operations.continuity"), table("service_objectives"),
                  table("backup_records")),
        domains=("legal", "education", "corporate", "ca"),
        note="The objectives half is real: a promise can only be recorded over one of three "
             "metrics this system measures from `orch_jobs`, and the database refuses the rest. "
             "The backup half is a register, not infrastructure — nothing here takes a copy of "
             "anything, so every row was entered by a person or reported through the API, and an "
             "empty register answers 'not known' rather than zero.",
    ),
    Capability(
        "platform.usage_metering", "Usage metering", "command_center",
        "What the product was used for, across every tenant, and each workspace's usage against "
        "the limits its plan states.",
        evidence=(module("Backend.operations.metering"), table("orch_jobs")),
        domains=("legal", "education"),
        note="No usage table: the event stream is `orch_jobs`, which carries the organization, "
             "operation, model, tokens, cost and timings of every expensive thing and keeps them "
             "through the retention sweep. The counts are the enforcing code's own definitions, "
             "so this cannot disagree with a refusal a customer received.",
    ),
    Capability(
        "platform.ai_operations", "Model operations", "command_center",
        "How the model layer is configured, the rules that route a prompt, and what the models "
        "actually produced.",
        declared="scaffold_only",
        evidence=(module("Backend.operations.ai"), module("Backend.llm.governance")),
        depends_on=("ai.generation",),
        domains=("legal", "education"),
        note="Read-only, and that is the honest state rather than an omission. The model layer "
             "resolves its models, VRAM table, costs and fallback from deployment settings, so a "
             "control that appeared to switch models would not. Making it changeable means putting "
             "a database override in front of `get_settings()` on the generation path, which needs "
             "its own stage and its own verification. `platform.ai.change` has no route.",
    ),
    Capability(
        "platform.infrastructure_metrics", "Infrastructure metrics", "infrastructure",
        "Host, pool and query-latency metrics beyond the dependency probes.",
        declared="scaffold_only",
        evidence=(table("dependency_health"),),
        domains=("legal", "education", "corporate", "ca"),
        note="What exists is the dependency probe set — postgres, the model, embeddings, "
             "pgvector, storage, OCR, PDF rendering, the queue and the external provider — with "
             "a state and a history each. Cloud metrics, pool depth and latency aggregates need "
             "a provider this deployment does not have.",
    ),
    Capability(
        "platform.operator_paging", "Paging the on-call", "infrastructure",
        "Reaching a member of staff who is not looking at the screen.",
        declared="not_implemented",
        domains=("legal", "education", "corporate", "ca"),
        note="Operator notices are written in-app, to the staff who hold a platform role. There "
             "is no paging channel, so nothing here may be described as an alert that will wake "
             "somebody.",
    ),
)

CAPABILITY_BY_KEY: dict[str, Capability] = {c.key: c for c in CAPABILITIES}
PRODUCT_BY_KEY: dict[str, Product] = {p.key: p for p in PRODUCTS}
DOMAIN_BY_KEY: dict[str, Domain] = {d.key: d for d in DOMAINS}
PERSONA_BY_KEY: dict[str, Persona] = {p.key: p for p in PERSONAS}


def dependency_order() -> list[str]:
    """Capability keys, dependencies before their dependents.

    Raises on a cycle. The catalogue is written by hand, and a cycle would make
    the state of every capability in it depend on itself — better refused at
    import of the check than resolved to something arbitrary at runtime.
    """
    order: list[str] = []
    seen: set[str] = set()
    walking: set[str] = set()

    def visit(key: str, trail: tuple[str, ...]) -> None:
        if key in seen:
            return
        if key in walking:
            raise ValueError(f"capability dependency cycle: {' -> '.join(trail + (key,))}")
        entry = CAPABILITY_BY_KEY.get(key)
        if entry is None:
            # A dependency on something the catalogue does not list. Recorded
            # as missing by `service.reconcile` rather than raised, so one typo
            # does not take the whole registry down.
            seen.add(key)
            return
        walking.add(key)
        for need in entry.depends_on:
            visit(need, trail + (key,))
        walking.discard(key)
        seen.add(key)
        order.append(key)

    for capability in CAPABILITIES:
        visit(capability.key, ())
    return order
