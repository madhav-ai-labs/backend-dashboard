"""
Format specification and resolution — how a document must be *presented*.

Separate from the content layer on purpose. `Madhav_AI_Legal_Drafting_Template_
Format_Specification.md` §5 splits three questions that were previously one:

    content template   what should the document say?     templates_registry.py
    format spec        how must it be presented?         this module
    filing spec        what must accompany it?           not built yet

and §10 of the statutory brief adds the rule that keeps them honest: **a format
profile must never be a reason to change substantive legal content.** Nothing in
this module touches draft text. It answers presentation questions only.

---

### Why this ships with exactly one profile

§56 — *"Court-specific formatting is a data problem, not an LLM memory
problem."* The registry is meant to hold a verified profile per court, sourced
from the URLs in §78 (sci.gov.in/forms, delhihighcourt.nic.in/web/e-filing,
patnahighcourt.gov.in/Rules.aspx). None of those has been fetched and checked
into this repository, so there is no honest Delhi or Patna profile to ship.

§48 is explicit about what to do instead: *"Do not populate unknown values with
guesses. Use null / UNKNOWN / REQUIRES_VERIFICATION rather than hallucinating."*

So: the resolver, the §28 fallback ladder and the §49 confidence signal are all
real and working, seeded with one `GENERIC_INDIA` profile that carries the app's
existing house typography (which is professional precedent — level 7 of the §23
source hierarchy, the lowest) and marks every court-specific value
REQUIRES_VERIFICATION. Every resolution against it returns LOW confidence and
the §28 warning verbatim.

Adding a real court profile later is a dict entry in `PROFILES`. No caller
changes.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Optional

# Sentinel for a value that a court/registry decides and we have not verified.
# Distinct from None, which means "not applicable to this document".
REQUIRES_VERIFICATION = "REQUIRES_VERIFICATION"

# Confidence (§49)
HIGH, MEDIUM, LOW, UNKNOWN = "HIGH", "MEDIUM", "LOW", "UNKNOWN"

# Source hierarchy (§23), highest authority first. A profile records which level
# it came from, because that is what its confidence is derived from.
SOURCE_STATUTE = "statute_or_rules"
SOURCE_COURT_RULES = "court_rules"
SOURCE_PRACTICE_DIRECTION = "practice_direction"
SOURCE_OFFICIAL_FORM = "official_form"
SOURCE_FILING_GUIDANCE = "official_filing_guidance"
SOURCE_REGISTRY_PRACTICE = "current_registry_practice"
SOURCE_PROFESSIONAL = "professional_precedent"

_CONFIDENCE_BY_SOURCE = {
    SOURCE_STATUTE: HIGH,
    SOURCE_COURT_RULES: HIGH,
    SOURCE_PRACTICE_DIRECTION: HIGH,
    SOURCE_OFFICIAL_FORM: HIGH,
    SOURCE_FILING_GUIDANCE: MEDIUM,
    SOURCE_REGISTRY_PRACTICE: MEDIUM,
    SOURCE_PROFESSIONAL: LOW,
}

# The §28 wording, used whenever the resolver falls all the way through.
NO_COURT_FORMAT_WARNING = (
    "No current court-specific prescribed format was located. Draft generated "
    "using the applicable general procedural structure; registry-specific "
    "requirements should be verified."
)


@dataclass(frozen=True)
class FormatSource:
    """Provenance for a profile (§50, §68). A format with no source is not a format."""

    source_type: str
    title: str
    url: Optional[str] = None
    # `verified` is deliberately separate from `verified_at`. A profile can be
    # recorded from a source that nobody has actually checked yet — that is the
    # state every profile is in today — and the difference between "we have not
    # looked" and "we looked and it is right" must be visible, not inferred
    # from a null timestamp.
    verified: bool = False
    verified_at: Optional[str] = None

    def as_dict(self) -> dict[str, Any]:
        return {"type": self.source_type, "title": self.title, "url": self.url,
                "verified": self.verified, "verified_at": self.verified_at}


@dataclass(frozen=True)
class FormatSpec:
    """One format profile, in the §48 shape."""

    format_spec_id: str
    document_family: str
    forum: Optional[str]
    state: Optional[str]
    district: Optional[str]
    law_version: str
    effective_from: Optional[str]
    effective_until: Optional[str]
    sources: tuple[FormatSource, ...]
    formatting: dict[str, Any]
    filing: dict[str, Any]
    structure: dict[str, Any]
    validation: dict[str, Any]

    @property
    def source_priority(self) -> str:
        return self.sources[0].source_type if self.sources else SOURCE_PROFESSIONAL

    def as_dict(self) -> dict[str, Any]:
        return {
            "format_spec_id": self.format_spec_id,
            "document_family": self.document_family,
            "forum": self.forum,
            "state": self.state,
            "district": self.district,
            "law_version": self.law_version,
            "effective_from": self.effective_from,
            "effective_until": self.effective_until,
            "sources": [s.as_dict() for s in self.sources],
            "formatting": self.formatting,
            "filing": self.filing,
            "structure": self.structure,
            "validation": self.validation,
        }


# ---------------------------------------------------------------------------
# The one profile we can honestly ship
# ---------------------------------------------------------------------------
#
# `formatting` holds what `pdf_export.py` already hardcoded. Moving it here does
# not make it authoritative -- it makes it *inspectable and overridable*, which
# is the whole point of §8 ("never hard-code one universal Indian legal document
# format"). Its source is this application's own house style, and it says so.
#
# Everything a court or registry actually decides is REQUIRES_VERIFICATION. Not
# a guess, not a default: an explicit statement that we do not know.

GENERIC_INDIA = FormatSpec(
    format_spec_id="GENERIC_INDIA_v2026",
    document_family="*",
    forum=None,
    state=None,
    district=None,
    law_version="current",
    effective_from=None,
    effective_until=None,
    sources=(
        FormatSource(
            source_type=SOURCE_PROFESSIONAL,
            title=(
                "Madhav.ai house drafting format. General Indian pleading conventions "
                "as previously hardcoded in drafting/pdf_export.py. NOT a court-issued "
                "or registry-verified specification."
            ),
            url=None,
            verified_at=None,
        ),
    ),
    formatting={
        "page": {"size": "A4", "orientation": "portrait"},
        "margins": {"top": "1in", "bottom": "1in", "left": "1.25in", "right": "1.25in"},
        "typography": {
            "body_font": '"Cambria", "Times New Roman", Georgia, serif',
            "body_size": "12pt",
            "heading_size": "13pt",
            "line_spacing": "1.6",
        },
        "paragraph": {"numbering": True, "alignment": "justified"},
        "page_number": {"position": "bottom-center", "skip_first_page": True},
        # A court decides these. We do not know them.
        "annexure": {"separator_page": REQUIRES_VERIFICATION,
                     "label_convention": REQUIRES_VERIFICATION},
        "signature": {"placement": REQUIRES_VERIFICATION},
        "header": {"enabled": False},
        "footer": {"enabled": True},
    },
    filing={
        "e_filing": REQUIRES_VERIFICATION,
        "index": REQUIRES_VERIFICATION,
        "memo_of_parties": REQUIRES_VERIFICATION,
        "bookmarking": REQUIRES_VERIFICATION,
        "affidavit": REQUIRES_VERIFICATION,
        "vakalatnama": REQUIRES_VERIFICATION,
        "court_fee": REQUIRES_VERIFICATION,
        "pdf_requirements": REQUIRES_VERIFICATION,
        "file_naming": REQUIRES_VERIFICATION,
        "upload_limits": REQUIRES_VERIFICATION,
    },
    structure={
        "court_heading": REQUIRES_VERIFICATION,
        "case_number_format": REQUIRES_VERIFICATION,
        "case_category": REQUIRES_VERIFICATION,
        "cause_title_convention": REQUIRES_VERIFICATION,
    },
    validation={
        "hard_rules": [],
        "warnings": [NO_COURT_FORMAT_WARNING],
    },
)

# format_spec_id -> FormatSpec. One entry today; court profiles slot in beside it.
PROFILES: dict[str, FormatSpec] = {GENERIC_INDIA.format_spec_id: GENERIC_INDIA}


# ---------------------------------------------------------------------------
# Forum inference
# ---------------------------------------------------------------------------
#
# §53 wants the picker to ask for the forum outright. It does not yet -- the
# catalogue collects a free-text court name -- so this reads the level out of
# that name. A guess about *which court the user named* is safe; it is only ever
# used to pick a format profile and to choose which bail provision to expect,
# and both report their confidence.

_FORUM_PATTERNS: list[tuple[str, str]] = [
    ("supreme_court", r"supreme\s+court"),
    ("high_court", r"high\s+court"),
    ("sessions", r"sessions|session\s+court|additional\s+sessions"),
    ("family_court", r"family\s+court"),
    ("consumer_commission", r"consumer|redressal\s+commission"),
    ("tribunal", r"tribunal|nclt|nclat|drt|drat|ngt|itat|cestat"),
    ("magistrate", r"magistrate|judicial\s+magistrate|cjm|mm\b|metropolitan"),
    ("district_court", r"district\s+court|civil\s+judge|district\s+judge"),
]


def infer_forum(court_name: str | None) -> Optional[str]:
    """Forum level from a free-text court name, or None if it cannot be told."""
    if not court_name:
        return None
    lowered = court_name.lower()
    for forum, pattern in _FORUM_PATTERNS:
        if re.search(pattern, lowered):
            return forum
    return None


# ---------------------------------------------------------------------------
# Resolution
# ---------------------------------------------------------------------------

@dataclass
class FormatResolution:
    """The §27 result object."""

    spec: FormatSpec
    confidence: str
    fallback_level: str
    warnings: list[str] = field(default_factory=list)
    requested: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "format_spec_id": self.spec.format_spec_id,
            "confidence": self.confidence,
            "source_priority": self.spec.source_priority,
            "fallback_level": self.fallback_level,
            "effective_date": self.spec.effective_from,
            "requested": self.requested,
            "required_sections": self.spec.structure,
            "filing_requirements": self.spec.filing,
            "formatting_rules": self.spec.formatting,
            "warnings": self.warnings,
        }


# The §28 ladder, most specific first. Each rung is a lookup key builder; the
# first rung that hits a profile wins, and the rung that hit is reported so a
# caller can see how far it had to fall.
_LADDER: list[tuple[str, str]] = [
    ("exact_court_and_document", "{family}.{document_type}.{forum}.{state}.{district}"),
    ("exact_court_and_family", "{family}.{forum}.{state}.{district}"),
    ("court_rules", "{family}.{forum}.{state}"),
    ("state_rules", "{family}.{state}"),
    ("national_rules", "{family}"),
]


def resolve_format(
    *,
    document_family: str,
    document_type: str,
    forum: str | None = None,
    court_name: str | None = None,
    state: str | None = None,
    district: str | None = None,
    law_version: str = "current",
) -> FormatResolution:
    """Pick the format profile for a document. Never invents one (§55).

    Falls through the §28 ladder and lands on the generic profile, which is
    currently the only one in the registry. The result always states its
    confidence and how far it fell, so a caller can never mistake the house
    style for a court's prescribed format.
    """
    resolved_forum = forum or infer_forum(court_name)
    requested = {
        "document_family": document_family,
        "document_type": document_type,
        "forum": resolved_forum,
        "court_name": court_name,
        "state": state,
        "district": district,
        "law_version": law_version,
    }

    for level, template in _LADDER:
        key = template.format(
            family=document_family, document_type=document_type,
            forum=resolved_forum or "*", state=state or "*", district=district or "*",
        )
        spec = PROFILES.get(key)
        if spec:
            return FormatResolution(
                spec=spec,
                confidence=_CONFIDENCE_BY_SOURCE.get(spec.source_priority, LOW),
                fallback_level=level,
                warnings=list(spec.validation.get("warnings", [])),
                requested=requested,
            )

    warnings = [NO_COURT_FORMAT_WARNING]
    if not resolved_forum:
        # Worth saying separately: this one the product can fix by asking.
        warnings.append(
            "The forum could not be determined from the court name supplied, so no "
            "forum-specific requirement could be applied."
        )
    return FormatResolution(
        spec=GENERIC_INDIA,
        confidence=LOW,
        fallback_level="general_professional_format",
        warnings=warnings,
        requested=requested,
    )
