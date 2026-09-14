"""What a proposed correction is allowed to become.

Auto-apply is a capability of this policy, not of the detector: the detector
proposes, and only this module decides whether a proposal waits for a person.
Every decision carries `POLICY_VERSION` and its reasons into the candidate and
the audit log, so "why was this applied without review" is always answerable.

The rules, from the review brief:

* **Review-only by default.** `HEALING_AUTO_APPLY` is off until the thresholds
  have been calibrated against real reviewed corrections.
* **Confidence alone is never enough.** A proposal reaches this module only if
  its evidence has already been checked mechanically (the quote is in the
  judgment; the value is in the quote). Auto-apply additionally needs an exact
  or deterministically normalised match.
* **Some fields are never auto-applied, whatever the confidence**: case identity,
  parties, court, case number, dates, citations, judges, outcome, provisions.
  Every field v1 heals is on that list — so in v1 the auto-apply path exists,
  is tested, and applies nothing. Making a field eligible is a deliberate,
  one-line change to `AUTO_ELIGIBLE_FIELDS`, after calibration.
* **Conflicting evidence always goes to a person.**
* **Thresholds are per correction class**, not one global number.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable

from Backend.config import get_settings
from Backend.healing.fields import FORMATTING, NOISE_REMOVAL, SUBSTANTIVE

POLICY_VERSION = "healing-policy-v1"

#: Never auto-applied, at any confidence, with the flag on or off.
NEVER_AUTO_FIELDS: frozenset[str] = frozenset({
    "case_title", "petitioner", "respondent",
    "court_name", "court_code", "bench", "judges",
    "case_number", "case_type",
    "judgment_date", "judgment_year",
    "primary_citation", "neutral_citation", "all_citations",
    "disposition", "outcome", "acts", "sections", "articles",
    "legal_doctrines",
})

#: Fields a proposal may be auto-applied to, once the flag is on. Empty in v1 —
#: see the module docstring. A field listed in NEVER_AUTO_FIELDS is refused even
#: if someone adds it here.
AUTO_ELIGIBLE_FIELDS: frozenset[str] = frozenset()

PENDING, AUTO_APPLIED = "pending", "auto_applied"


@dataclass(frozen=True)
class Decision:
    status: str
    auto_apply: bool
    reasons: tuple[str, ...]
    policy_version: str = POLICY_VERSION
    #: Would this proposal have been auto-applied had the flag been on? Recorded
    #: so the calibration the brief asks for can be measured before enabling it.
    would_auto_apply: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "auto_apply": self.auto_apply,
            "would_auto_apply": self.would_auto_apply,
            "reasons": list(self.reasons),
            "policy_version": self.policy_version,
        }


@dataclass
class PolicyInput:
    field: str
    correction_class: str
    confidence: float
    evidence_match: str  # exact | normalized | none
    conflict: bool
    source_trusted: bool = True
    extra: dict[str, Any] = field(default_factory=dict)


def thresholds(settings: Any = None) -> dict[str, float | None]:
    """Minimum confidence per class. None means never auto-applied."""
    settings = settings or get_settings()
    return {
        FORMATTING: float(settings.healing_auto_apply_formatting_threshold),
        NOISE_REMOVAL: None,
        SUBSTANTIVE: None,
    }


def decide(
    proposal: PolicyInput,
    *,
    settings: Any = None,
    eligible_fields: Iterable[str] | None = None,
) -> Decision:
    """Review, or auto-apply. Every reason a proposal is held back is recorded."""
    settings = settings or get_settings()
    eligible = frozenset(AUTO_ELIGIBLE_FIELDS if eligible_fields is None else eligible_fields)
    reasons: list[str] = []

    if proposal.field in NEVER_AUTO_FIELDS:
        reasons.append(f"{proposal.field} is a field that is never corrected without review")
    elif proposal.field not in eligible:
        reasons.append(f"{proposal.field} is not enabled for automatic correction")
    if proposal.conflict:
        reasons.append("another proposal for this field disagrees")
    if not proposal.source_trusted:
        reasons.append("the source text is not trusted enough")
    if proposal.evidence_match not in ("exact", "normalized"):
        reasons.append("the proposed value is not matched in the judgment text")

    threshold = thresholds(settings).get(proposal.correction_class)
    if threshold is None:
        reasons.append(f"{proposal.correction_class} corrections are always reviewed")
    elif proposal.confidence < threshold:
        reasons.append(f"confidence {proposal.confidence:.2f} is below the {threshold:.2f} threshold")

    eligible_now = not reasons
    if not settings.healing_auto_apply:
        reasons.append("automatic correction is disabled (HEALING_AUTO_APPLY=false)")

    if eligible_now and settings.healing_auto_apply:
        return Decision(AUTO_APPLIED, True, ("all auto-apply conditions met",), would_auto_apply=True)
    return Decision(PENDING, False, tuple(reasons), would_auto_apply=eligible_now)
