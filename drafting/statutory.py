"""
Statutory-reference validation. Reads generated text; never writes it.

This module replaces the regex substitution that used to live in
`_sanitize_regular_bail_content()`, which silently rewrote "section 482 BNSS"
into "section 483 BNSS" inside the lawyer's draft. Two rules forbid that:

* Format specification §75 — "Never silently convert legacy statutory
  references into current statutory references."
* The product principle this layer was commissioned under: *Madhav should be an
  intelligent legal drafting assistant, NOT an invisible legal-text editor.
  Catch potential statutory errors aggressively, explain them clearly, suggest a
  correction when sufficiently supported, but never silently alter the lawyer's
  legal text.*

So the pipeline is:

    GENERATION -> EXTRACT -> VALIDATE -> flag + suggest -> LAWYER APPROVES -> apply

and the apply step happens in the editor, through the existing "Apply
Suggestion" affordance, under the lawyer's hand. **There is deliberately no
function in this module that returns modified draft text.**

Priority order, in the words of the brief: ACCURACY > TRANSPARENCY >
AUDITABILITY > AUTOMATION.

---

### On the mapping table's authority

Every row carries provenance and an explicit `verified` flag. Nothing here is
marked verified, because no official source has been fetched and checked in
this codebase yet: the rows are the correspondences this repository *already
asserted* before this module existed (in `_bail_law_instruction` and the old
sanitizer) plus the framework-level transition stated in `BNS_NOTE`. They are
therefore capped at MEDIUM confidence and always phrased as a suggestion for
the lawyer to confirm.

A section that is not in the table returns UNKNOWN. It is never guessed at —
format spec §48: "Do not populate unknown values with guesses."

When an official India Code / court source is checked in, set `verified=True`
and `last_verified`, and HIGH confidence becomes available to that row.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Iterable, Optional

# ---------------------------------------------------------------------------
# Vocabulary
# ---------------------------------------------------------------------------

# Validation states (brief, point 6)
VERIFIED_MATCH = "VERIFIED_MATCH"
MISMATCH = "MISMATCH"
POSSIBLE_MISMATCH = "POSSIBLE_MISMATCH"
LEGACY_REFERENCE = "LEGACY_REFERENCE"
UNKNOWN = "UNKNOWN"
REQUIRES_LAWYER_REVIEW = "REQUIRES_LAWYER_REVIEW"

# Confidence (brief, point 4). Never present an uncertain mapping as fact.
HIGH, MEDIUM, LOW, CONF_UNKNOWN = "HIGH", "MEDIUM", "LOW", "UNKNOWN"

# Legal regimes (format spec §3.5 / §35)
CURRENT, LEGACY, MIXED, REGIME_UNKNOWN = "CURRENT", "LEGACY", "MIXED", "UNKNOWN"

# The three new codes came into force on this date. Stated in BNS_NOTE, which
# predates this module.
CUTOVER = date(2024, 7, 1)

CURRENT_STATUTES = {"BNS", "BNSS", "BSA"}
LEGACY_STATUTES = {"IPC", "CrPC", "IEA"}

# A statute's own year, part of its name. Needed because a suggestion that
# swaps CrPC for BNSS must swap 1973 for 2023 as well -- "Section 482 of the
# BNSS, 1973" would be a new error introduced by the correction itself.
STATUTE_YEAR = {"BNS": "2023", "BNSS": "2023", "BSA": "2023",
                "IPC": "1860", "CrPC": "1973", "IEA": "1872"}

# Reference URL for the procedural code, cited in the master specification.
# Recorded as a pointer for a future verification pass, NOT as a checked source.
_BNSS_URL = "https://www.indiacode.nic.in/bitstream/123456789/20340/1/bnss%2C_2023.pdf"


@dataclass(frozen=True)
class Provenance:
    """Where a mapping came from, so a suggestion can be audited (brief, point 7)."""

    source_type: str  # "official_legislation" | "official_court" | "codebase_assertion"
    detail: str
    reference_url: Optional[str] = None
    verified: bool = False
    last_verified: Optional[str] = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "source_type": self.source_type,
            "detail": self.detail,
            "reference_url": self.reference_url,
            "verified": self.verified,
            "last_verified": self.last_verified,
        }


_REPO_ASSERTION = Provenance(
    source_type="codebase_assertion",
    detail=(
        "Correspondence already asserted in Backend/drafting before this validation "
        "layer existed. Not yet checked against an official source."
    ),
    reference_url=_BNSS_URL,
    verified=False,
)

#: Stated by the advocate who tested the product against a real paper book on
#: 23 Dec 2026 (`LAWYER_TEST_5_DRAFTING.md`, finding D1), which names both the
#: wrong provision each template cited and the right one. A practitioner's
#: written statement is a better source than this codebase had for any of it --
#: but it is still not the bare Act, so `verified` stays False and every
#: finding built on it says "confirm before filing".
_LAWYER_REPORT = Provenance(
    source_type="codebase_assertion",
    detail=(
        "Stated in LAWYER_TEST_5_DRAFTING.md finding D1 (23 Dec 2026) by the advocate "
        "who tested the product. Not yet checked against the bare Act."
    ),
    reference_url=None,
)

_TRANSITION_NOTE = Provenance(
    source_type="codebase_assertion",
    detail=(
        "Framework transition stated in templates_registry.BNS_NOTE: BNS/BNSS/BSA "
        "replaced IPC/CrPC/Indian Evidence Act with effect from 1 July 2024."
    ),
    reference_url=_BNSS_URL,
    verified=False,
)


# ---------------------------------------------------------------------------
# Mapping table
# ---------------------------------------------------------------------------

# (legacy statute, legacy section) -> (current statute, current section, provenance)
#
# Deliberately tiny. Only correspondences this repository already relied on are
# present; the rest of the code is expected to return UNKNOWN rather than grow
# this table by inference.
SECTION_MAP: dict[tuple[str, str], tuple[str, str, Provenance]] = {
    ("CrPC", "438"): ("BNSS", "482", _REPO_ASSERTION),  # anticipatory bail
    ("CrPC", "439"): ("BNSS", "483", _REPO_ASSERTION),  # High Court / Court of Session
    ("CrPC", "437"): ("BNSS", "480", _REPO_ASSERTION),  # non-bailable offence, Magistrate
    # Added 26 Dec 2026 from the lawyer test's own statement of the right
    # provision. Both carry the weight of a default bail application and a
    # statutory (undertrial) bail application respectively, which is why the
    # two templates below can declare a founding provision at all.
    ("CrPC", "167(2)"): ("BNSS", "187(3)", _LAWYER_REPORT),  # default bail
    ("CrPC", "436A"): ("BNSS", "479", _LAWYER_REPORT),       # statutory/undertrial bail
}
REVERSE_SECTION_MAP: dict[tuple[str, str], tuple[str, str, Provenance]] = {
    (new_statute, new_section): (old_statute, old_section, prov)
    for (old_statute, old_section), (new_statute, new_section, prov) in SECTION_MAP.items()
}

# Framework-level correspondence, used when only the statute is recognisable.
STATUTE_MAP: dict[str, str] = {"IPC": "BNS", "CrPC": "BNSS", "IEA": "BSA"}
REVERSE_STATUTE_MAP: dict[str, str] = {v: k for k, v in STATUTE_MAP.items()}

# Section numbers that are the CrPC bail provisions. Seeing one of these
# attached to "BNSS" is the commonest model slip -- it has kept the old number
# and swapped only the statute label. Flagged, never corrected in place.
CRPC_BAIL_NUMBERS = {"436", "437", "438", "439"}

# What each bail document should cite, where this codebase already took a view.
# `None` means no expectation is asserted, so validation stays silent rather
# than inventing one.
EXPECTED_PROVISION: dict[str, dict[str, Any]] = {
    "bail_anticipatory": {"statute": "BNSS", "section": "482", "provenance": _REPO_ASSERTION},
    "bail_transit": {"statute": "BNSS", "section": "482", "provenance": _REPO_ASSERTION},
    # Regular bail is forum-dependent: the Court of Session and the High Court
    # exercise a different power from a Magistrate. Resolved in `expected_for()`.
    "bail_regular": {"forum_dependent": True, "provenance": _REPO_ASSERTION},
    # Declared 26 Dec 2026. Each is a provision the lawyer test named outright,
    # and each is a template whose draft cited a section that does not exist or
    # does something else entirely. ⚠️ A template is listed here ONLY where
    # one provision founds every document of the type -- see the four left out
    # below, which is the more important half of this table.
    "bail_default": {"statute": "BNSS", "section": "187(3)", "provenance": _LAWYER_REPORT},
    "bail_temporary": {"statute": "BNSS", "section": "479", "provenance": _LAWYER_REPORT},
    "consumer_complaint": {"statute": "CPA", "section": "35", "provenance": _LAWYER_REPORT},
    # Divorce is founded on section 13 whatever the ground, and the ground
    # decides the sub-clause -- so the section is asserted and the sub-clause is
    # not. `_expectation_finding` matches a sub-clause of the expected section
    # as within it and says the sub-clause was not checked, which catches
    # "section 30 of the Hindu Marriage Act" (not section 13 at all) without
    # pretending to know whether the ground pleaded is cruelty or desertion.
    "divorce_contested": {"statute": "HMA", "section": "13", "sub_clause_open": True,
                          "provenance": _LAWYER_REPORT},
}

#: Templates deliberately left out of EXPECTED_PROVISION, with the reason. A
#: missing entry means validation stays silent, which is the safe direction --
#: but silence for an unexamined reason is how 28 of 31 templates came to assert
#: nothing at all, so the reason is written down.
#:
#: ⛔ `eviction_petition` -- rent control is STATE legislation. The test's
#:    draft should have pleaded section 14(1)(e) of the Delhi Rent Control Act,
#:    but a Mumbai eviction is under the Maharashtra Rent Control Act and a
#:    Bangalore one under the Karnataka Rent Act. Declaring Delhi's Act for
#:    every eviction in India would replace a wrong citation with a confidently
#:    wrong one. Needs the jurisdiction, which the form does not collect.
#: ⏭ `discharge_application`, `criminal_appeal`, `revision_petition_criminal`,
#:    `legal_notice`, `reply_to_legal_notice` -- the test states what each got
#:    WRONG without stating what is right, and these are not provisions to
#:    settle from this codebase's own reading. They want a practitioner's answer.
TEMPLATES_WITHOUT_PROVISION_REASON = "see the note above EXPECTED_PROVISION"


def expected_for(template_key: str, forum: str | None) -> Optional[dict[str, Any]]:
    """The provision a document of this type is expected to cite, or None.

    Returning None is a real answer: it means no expectation is asserted for
    this document, so a reference in it can only be VERIFIED_MATCH-by-absence
    or UNKNOWN, never MISMATCH. Format spec §35 wants the system to know the
    provision from the document type -- but only where it actually does.
    """
    rule = EXPECTED_PROVISION.get(template_key)
    if not rule:
        return None
    if not rule.get("forum_dependent"):
        return {"statute": rule["statute"], "section": rule["section"],
                "sub_clause_open": bool(rule.get("sub_clause_open")),
                "provenance": rule["provenance"]}

    forum_text = (forum or "").lower()
    if "high court" in forum_text or "session" in forum_text:
        return {"statute": "BNSS", "section": "483", "provenance": rule["provenance"]}
    if "magistrate" in forum_text:
        return {"statute": "BNSS", "section": "480", "provenance": rule["provenance"]}
    # Forum unknown -- both are defensible, so assert neither.
    return None


# ---------------------------------------------------------------------------
# Regime
# ---------------------------------------------------------------------------

def resolve_regime(incident_date: date | None) -> str:
    """Which body of law governs, from when the offence/incident occurred.

    Format spec §35: a 2019 FIR is an IPC/CrPC/Evidence Act proceeding and does
    not become a BNS/BNSS/BSA proceeding merely because the application is
    drafted in 2026. With no date the honest answer is UNKNOWN -- which makes
    legacy references acceptable rather than wrong.
    """
    if incident_date is None:
        return REGIME_UNKNOWN
    return CURRENT if incident_date >= CUTOVER else LEGACY


def parse_date(value: str | None) -> date | None:
    """Parse the date formats the drafting form and the corpus actually produce."""
    if not value:
        return None
    text = str(value).strip()[:10]
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y"):
        try:
            return date(*[int(p) for p in _reorder(text, fmt)])
        except (ValueError, TypeError):
            continue
    return None


def _reorder(text: str, fmt: str) -> list[str]:
    parts = re.split(r"[-/]", text)
    if len(parts) != 3:
        raise ValueError(text)
    if fmt == "%Y-%m-%d":
        return parts
    return [parts[2], parts[1], parts[0]]


# ---------------------------------------------------------------------------
# Extraction
# ---------------------------------------------------------------------------

# BNSS before BNS: "BNS" is a prefix of "BNSS", so the shorter alternative would
# swallow the longer one and every BNSS reference would read as a BNS reference.
_STATUTE_PATTERNS: list[tuple[str, str]] = [
    ("BNSS", r"BNSS|Bharatiya\s+Nagarik\s+Suraksha\s+Sanhita"),
    ("BNS", r"BNS|Bharatiya\s+Nyaya\s+Sanhita"),
    ("BSA", r"BSA|Bharatiya\s+Sakshya\s+Adhiniyam"),
    ("CrPC", r"Cr\.?\s?P\.?\s?C\.?|Code\s+of\s+Criminal\s+Procedure"),
    ("IPC", r"IPC|Indian\s+Penal\s+Code"),
    ("IEA", r"Indian\s+Evidence\s+Act|Evidence\s+Act"),
    # The civil Acts the drafting catalogue actually builds documents on. Until
    # 26 Dec 2026 this list was the six criminal codes alone, so **six of the
    # ten wrong citations the lawyer test found were invisible to the checker**:
    # a Hindu Marriage Act or Consumer Protection Act reference extracted to
    # nothing at all, and a reference nobody extracts is a reference nobody can
    # flag. Declaring a governing provision for those templates would have done
    # nothing on its own -- this list is what has to come first.
    ("HMA", r"Hindu\s+Marriage\s+Act"),
    ("CPA", r"Consumer\s+Protection\s+Act"),
    ("TPA", r"Transfer\s+of\s+Property\s+Act"),
    ("ICA", r"Indian\s+Contract\s+Act|Contract\s+Act"),
    ("CPC", r"C\.?\s?P\.?\s?C\.?|Code\s+of\s+Civil\s+Procedure"),
    ("DVA", r"Protection\s+of\s+Women\s+from\s+Domestic\s+Violence\s+Act"),
    ("NIA", r"Negotiable\s+Instruments\s+Act"),
]
_STATUTE_ALTERNATION = "|".join(f"(?P<s_{name}>{pattern})" for name, pattern in _STATUTE_PATTERNS)

# "Section 482 BNSS 2023", "u/s 439 of the CrPC", "Section 318(4) BNS"
_SECTION_RE = re.compile(
    r"(?P<lead>[Ss]ections?|u/s|U/S)\s*"
    r"(?P<section>\d{1,3}[A-Z]?(?:\((?:\d+|[ivxlc]{1,4}|[a-z]{1,3})\))*)"
    r"(?P<middle>(?:\s+of)?(?:\s+the)?\s+)"
    rf"(?:{_STATUTE_ALTERNATION})"
    r"(?P<year>,?\s*(?:19|20)\d{2})?",
)

# The correct transitional form the formatting rules ask for:
# "Section 483 BNSS 2023 (formerly Section 439 CrPC)". Detected first so the
# pair validates as one reference instead of being flagged twice.
_PAIR_RE = re.compile(
    r"\(\s*(?:formerly|erstwhile|earlier|previously)\s+"
    r"[Ss]ections?\s*(?P<old_section>\d{1,3}[A-Z]?(?:\(\d+\))?)"
    r"(?:\s+of)?(?:\s+the)?\s+"
    r"(?P<old_statute>BNSS|BNS|BSA|Cr\.?\s?P\.?\s?C\.?|IPC|Code\s+of\s+Criminal\s+Procedure|"
    r"Indian\s+Penal\s+Code|Indian\s+Evidence\s+Act|Evidence\s+Act)"
    r"[^)]*\)",
    re.IGNORECASE,
)


@dataclass
class StatutoryReference:
    """One statutory reference, exactly as the model wrote it."""

    raw: str
    statute: str
    section: str
    start: int
    end: int
    paired_with: Optional[tuple[str, str]] = None  # (statute, section) of the cross-reference

    @property
    def is_current(self) -> bool:
        return self.statute in CURRENT_STATUTES

    @property
    def key(self) -> tuple[str, str]:
        return (self.statute, self.section)


def _statute_from_match(match: re.Match[str]) -> str | None:
    for name, _ in _STATUTE_PATTERNS:
        if match.groupdict().get(f"s_{name}"):
            return name
    return None


def _normalise_statute(text: str) -> str | None:
    cleaned = re.sub(r"[.\s]", "", text).upper()
    if cleaned.startswith("BNSS") or "NAGARIK" in cleaned:
        return "BNSS"
    if cleaned.startswith("BNS") or "NYAYA" in cleaned:
        return "BNS"
    if cleaned.startswith("BSA") or "SAKSHYA" in cleaned:
        return "BSA"
    if cleaned.startswith("CRPC") or "CRIMINALPROCEDURE" in cleaned:
        return "CrPC"
    if cleaned.startswith("IPC") or "PENALCODE" in cleaned:
        return "IPC"
    if "EVIDENCEACT" in cleaned:
        return "IEA"
    return None


def extract_references(text: str) -> list[StatutoryReference]:
    """Every statutory reference in the draft, in document order.

    Pure read. The offsets let a caller show the reference in context; nothing
    here rewrites the string.
    """
    if not text:
        return []

    refs: list[StatutoryReference] = []
    # End offset of the last consumed pair. The "(formerly Section 438 CrPC)"
    # half of a correct transitional citation is part of that citation -- left
    # to itself the scanner finds it again and reports the lawyer's *correct*
    # cross-reference as a legacy-provision problem.
    consumed_to = -1
    for match in _SECTION_RE.finditer(text):
        if match.start() < consumed_to:
            continue
        statute = _statute_from_match(match)
        if not statute:
            continue
        ref = StatutoryReference(
            raw=match.group(0),
            statute=statute,
            section=match.group("section"),
            start=match.start(),
            end=match.end(),
        )
        # A cross-reference immediately following makes this the correct
        # transitional form rather than two competing citations.
        trailing = text[match.end(): match.end() + 80]
        pair = _PAIR_RE.match(trailing.lstrip())
        if pair:
            old = _normalise_statute(pair.group("old_statute"))
            if old:
                offset = len(trailing) - len(trailing.lstrip())
                ref.paired_with = (old, pair.group("old_section"))
                ref.raw = match.group(0) + trailing[: offset + pair.end()]
                ref.end = match.end() + offset + pair.end()
                consumed_to = ref.end
        refs.append(ref)
    return refs


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------

@dataclass
class StatutoryFinding:
    """One validated reference. `original` is never modified."""

    original: str
    status: str
    confidence: str
    reason: str
    regime: str
    suggested: Optional[str] = None
    provenance: Optional[dict[str, Any]] = None
    decision: str = "PENDING"  # PENDING | ACCEPTED | REJECTED

    @property
    def needs_review(self) -> bool:
        return self.status in {MISMATCH, POSSIBLE_MISMATCH, UNKNOWN, REQUIRES_LAWYER_REVIEW}

    def as_dict(self) -> dict[str, Any]:
        return {
            "original": self.original,
            "suggested": self.suggested,
            "status": self.status,
            "confidence": self.confidence,
            "reason": self.reason,
            "regime": self.regime,
            "provenance": self.provenance,
            "decision": self.decision,
        }


@dataclass
class StatutoryValidation:
    regime: str
    findings: list[StatutoryFinding] = field(default_factory=list)

    @property
    def status(self) -> str:
        if any(f.status == MISMATCH for f in self.findings):
            return REQUIRES_LAWYER_REVIEW
        if any(f.needs_review for f in self.findings):
            return REQUIRES_LAWYER_REVIEW
        if self.findings:
            return VERIFIED_MATCH
        return UNKNOWN

    def as_dict(self) -> dict[str, Any]:
        """The audit record (brief, point 7). Persisted, never overwritten."""
        return {
            "regime": self.regime,
            "status": self.status,
            "findings": [f.as_dict() for f in self.findings],
        }

    def as_insights(self) -> list[dict[str, Any]]:
        """Findings as Drafting Studio insight cards.

        `kind: "clause"` with `original` and `replacement` is exactly what
        `DraftingWorkspace.applySuggestion()` already consumes -- so a
        suggestion can only reach the document by the lawyer pressing Apply,
        which is the explicit-approval step the brief requires. Status,
        confidence and reason ride in the visible title/body text, so no
        frontend type has to change for them to be seen.
        """
        cards: list[dict[str, Any]] = []
        # A statute cited three times produced three identical cards. The audit
        # record keeps every occurrence -- that is what makes it an audit -- but
        # the panel says a thing once.
        seen: set[tuple[str, str]] = set()
        for index, finding in enumerate(self.findings):
            if not finding.needs_review:
                continue
            mark = (re.sub(r"\s+", " ", finding.original.strip().lower()), finding.status)
            if mark in seen:
                continue
            seen.add(mark)
            card: dict[str, Any] = {
                "id": f"statutory-{index}-{re.sub(r'[^a-z0-9]+', '-', finding.original.lower())[:40]}",
                "kind": "clause",
                # Statutory validation is deterministic: it outranks the model,
                # and the panel groups it with the other rule findings.
                "source": "rule",
                "severity": "warning" if finding.status in (MISMATCH, POSSIBLE_MISMATCH) else "info",
                "confidence": finding.confidence,
                "title": f"Statutory reference: {_STATUS_LABEL.get(finding.status, finding.status)}",
                "body": (
                    f"{finding.reason} "
                    f"Confidence: {finding.confidence}. Legal regime: {finding.regime}. "
                    + (
                        f'Suggested: "{finding.suggested}". This is a suggestion only — '
                        "the draft is unchanged until you apply it."
                        if finding.suggested
                        else "No verified correspondence is available, so no correction is proposed."
                    )
                ),
                "anchor": finding.original,
            }
            # Only offer an apply-able replacement when there is something to
            # apply. A card with `replacement` absent renders as a note.
            if finding.suggested:
                card["original"] = finding.original
                card["replacement"] = finding.suggested
            cards.append(card)
        return cards


_STATUS_LABEL = {
    MISMATCH: "does not match this document type",
    POSSIBLE_MISMATCH: "may be incorrect",
    LEGACY_REFERENCE: "legacy provision, preserved",
    UNKNOWN: "could not be verified",
    REQUIRES_LAWYER_REVIEW: "requires review",
}


def _rewrite_statute_label(raw: str, old_statute: str, new_statute: str,
                           old_section: str, new_section: str) -> str:
    """Build the SUGGESTED text. Never applied here — returned for display.

    The result is shown to the lawyer next to the original and only reaches the
    document if they press Apply. It still has to be right: a correction that
    introduces a second error is worse than no correction.
    """
    # `\b` after the section, only where the section ends in a word character.
    # "318(4)" ends in ")", and a trailing \b there would never match.
    tail = r"\b" if old_section[-1].isalnum() else ""
    suggestion = re.sub(rf"\b{re.escape(old_section)}{tail}", new_section, raw, count=1)
    for name, pattern in _STATUTE_PATTERNS:
        if name == old_statute:
            suggestion = re.sub(pattern, new_statute, suggestion, count=1)
            break
    # The year is part of the statute's name, so it has to travel with it —
    # otherwise correcting CrPC to BNSS yields "the BNSS, 1973".
    old_year, new_year = STATUTE_YEAR.get(old_statute), STATUTE_YEAR.get(new_statute)
    if old_year and new_year and old_year != new_year:
        suggestion = re.sub(rf"\b{old_year}\b", new_year, suggestion)
    return suggestion


def validate(
    text: str,
    *,
    template_key: str,
    regime: str = REGIME_UNKNOWN,
    forum: str | None = None,
) -> StatutoryValidation:
    """Validate every statutory reference in a draft. Returns findings only.

    The draft text is not touched, returned, or modified. Callers that want the
    draft get it from the model output they already hold.
    """
    result = StatutoryValidation(regime=regime)
    expected = expected_for(template_key, forum)

    for ref in extract_references(text):
        result.findings.append(_validate_one(ref, regime=regime, expected=expected))
    return result


def _same_code_family(a: str, b: str) -> bool:
    """Whether two statute labels name the same code across the 2024 transition.

    CrPC and BNSS are one family, IPC and BNS another, IEA and BSA a third. The
    distinction carries the whole weight of the expectation check below: a bail
    application is founded on a PROCEDURAL provision, while the offences in its
    title are PENAL ones. Comparing the draft's citation against the expected
    provision only within a family is what lets "Section 43A CrPC" be flagged in
    a document expecting BNSS 187(3) while "Section 302 IPC" in the same title
    is left alone -- it is the offence charged, not the power invoked.
    """
    if a == b:
        return True
    return STATUTE_MAP.get(a) == b or STATUTE_MAP.get(b) == a


def _expectation_finding(
    ref: StatutoryReference,
    expected: dict[str, Any],
    regime: str,
) -> Optional[StatutoryFinding]:
    """Compare one reference against the provision this document is founded on.

    Returns None when the reference is not in the expected provision's code
    family, which means this check has nothing to say about it.
    """
    if not _same_code_family(ref.statute, expected["statute"]):
        return None

    want_statute, want_section = expected["statute"], expected["section"]

    # Defer to the two branches below that diagnose their cases more precisely
    # than "founded on a different provision" ever could. Running ahead of them
    # was a real regression, caught by `statutory_check` rather than reasoned
    # about: a CrPC bail number wearing a BNSS label became a generic MISMATCH
    # and lost the sentence that actually helps -- "the statute label may have
    # been changed without the section number" -- and a legitimate legacy
    # citation lost its transitional explanation. This check exists for the
    # citation nothing else can speak about, not to pre-empt the ones that can.
    if ref.statute in CURRENT_STATUTES and ref.section in CRPC_BAIL_NUMBERS:
        return None
    if ref.statute != want_statute and SECTION_MAP.get((ref.statute, ref.section)):
        return None

    if ref.statute == want_statute:
        if ref.section == want_section:
            return StatutoryFinding(
                original=ref.raw, status=VERIFIED_MATCH, confidence=MEDIUM,
                reason="Matches the provision expected for this document type.",
                regime=regime, provenance=expected["provenance"].as_dict(),
            )
        # A sub-clause of the expected section, where the sub-clause depends on
        # what is pleaded rather than on the document type. Section right,
        # sub-clause unchecked -- and said in those words, because reporting it
        # as a match would be the same unchecked claim this phase removed from
        # the legacy branch.
        if expected.get("sub_clause_open") and ref.section.startswith(f"{want_section}("):
            return StatutoryFinding(
                original=ref.raw, status=UNKNOWN, confidence=CONF_UNKNOWN,
                reason=(
                    f"Section {want_section} {want_statute} is the provision this document "
                    "type is founded on, and this is a sub-clause of it. Which sub-clause "
                    "applies depends on the ground pleaded, and that was not checked. "
                    "Confirm the sub-clause against the ground before filing."
                ),
                regime=regime, provenance=expected["provenance"].as_dict(),
            )
        return StatutoryFinding(
            original=ref.raw, status=MISMATCH, confidence=MEDIUM,
            reason=(
                f"This document type is founded on section {want_section} {want_statute}, "
                f"but section {ref.section} is cited. Confirm which is correct on these "
                "facts before filing."
            ),
            regime=regime,
            suggested=_rewrite_statute_label(ref.raw, ref.statute, want_statute,
                                             ref.section, want_section),
            provenance=expected["provenance"].as_dict(),
        )

    # Same family, the other code. The draft may be citing the correct legacy
    # equivalent, which is right rather than wrong -- but only a held
    # correspondence can establish that, and three are held in total.
    counterpart = SECTION_MAP.get((ref.statute, ref.section))
    if counterpart and (counterpart[0], counterpart[1]) == (want_statute, want_section):
        return StatutoryFinding(
            original=ref.raw, status=LEGACY_REFERENCE, confidence=MEDIUM,
            reason=(
                f"The legacy equivalent of section {want_section} {want_statute}, which is "
                "the provision this document type is founded on."
            ),
            regime=regime, provenance=counterpart[2].as_dict(),
        )
    return StatutoryFinding(
        original=ref.raw, status=POSSIBLE_MISMATCH, confidence=LOW,
        reason=(
            f"This document type is founded on section {want_section} {want_statute}. The "
            f"draft cites section {ref.section} of the {ref.statute}, and no verified "
            "correspondence between the two is held, so neither can be confirmed as the "
            "other. Check which provision this application is actually made under."
        ),
        regime=regime, provenance=expected["provenance"].as_dict(),
    )


def _validate_one(
    ref: StatutoryReference,
    *,
    regime: str,
    expected: Optional[dict[str, Any]],
) -> StatutoryFinding:
    # 1. The correct transitional form: both codes cross-referenced, and the
    #    pair agrees with the table. Nothing to flag.
    if ref.paired_with:
        old_key = ref.paired_with if ref.paired_with[0] in LEGACY_STATUTES else ref.key
        new_key = ref.key if ref.is_current else ref.paired_with
        mapped = SECTION_MAP.get(old_key)
        if mapped and (mapped[0], mapped[1]) == new_key:
            return StatutoryFinding(
                original=ref.raw, status=VERIFIED_MATCH, confidence=MEDIUM,
                reason="Cross-referenced to both codes, and the correspondence matches.",
                regime=regime, provenance=mapped[2].as_dict(),
            )

    # 2. What this document type is founded on, checked across the transition.
    #    ⚠️ This runs BEFORE the legacy branches, and the order IS the fix.
    #    "Section 43A CrPC" in a default bail application used to meet the
    #    legacy branch first, which asked only whether the CODE suited the
    #    proceeding's date -- it did -- and returned "very likely correct".
    #    The section was never compared against the provision the document is
    #    actually founded on, because the old comparison required the statute
    #    labels to be equal and these differ.
    if expected:
        found = _expectation_finding(ref, expected, regime)
        if found is not None:
            return found

    # 3. A legacy reference is not automatically an error (brief, point 5).
    if ref.statute in LEGACY_STATUTES:
        if regime == LEGACY:
            # ⛔ This used to end "This is very likely correct and has been left
            # exactly as drafted." -- a claim about a section nothing had
            # checked. It is what let "Section 43A CrPC" through six times in
            # one default bail application: 43A does not exist, but the statute
            # is a legacy one and the proceeding predated 1 July 2024, so the
            # draft was told it was very likely right. **What is known here is
            # the CODE, never the SECTION.** Say exactly that much and no more;
            # if a section index is ever held for this statute, an existence
            # check belongs in front of this branch, not inside the sentence.
            return StatutoryFinding(
                original=ref.raw, status=LEGACY_REFERENCE, confidence=MEDIUM,
                reason=(
                    "A legacy provision in a proceeding that predates 1 July 2024, so the "
                    "legacy code is the right one to cite. Whether this section number "
                    "exists in it, and whether it grants the relief sought, was not "
                    "checked -- no section index is held for this statute. Verify the "
                    "number against the bare Act before filing."
                ),
                regime=regime, provenance=_TRANSITION_NOTE.as_dict(),
            )
        if regime == REGIME_UNKNOWN:
            return StatutoryFinding(
                original=ref.raw, status=LEGACY_REFERENCE, confidence=LOW,
                reason=(
                    "A legacy provision. The date of the offence was not supplied, so "
                    "whether the proceeding is governed by the old or the new code "
                    "could not be determined. No correction is proposed."
                ),
                regime=regime, provenance=_TRANSITION_NOTE.as_dict(),
            )
        # regime == CURRENT: modernisation is worth suggesting, never applying.
        mapped = SECTION_MAP.get(ref.key)
        if mapped:
            return StatutoryFinding(
                original=ref.raw, status=POSSIBLE_MISMATCH, confidence=MEDIUM,
                reason=(
                    "A legacy provision cited in a proceeding that appears to be governed "
                    "by the current code."
                ),
                regime=regime,
                suggested=_rewrite_statute_label(ref.raw, ref.statute, mapped[0],
                                                 ref.section, mapped[1]),
                provenance=mapped[2].as_dict(),
            )
        return StatutoryFinding(
            original=ref.raw, status=UNKNOWN, confidence=CONF_UNKNOWN,
            reason=(
                f"A {ref.statute} provision cited in a proceeding that appears to be "
                f"governed by {STATUTE_MAP.get(ref.statute, 'the current code')}. No verified "
                "correspondence for this section is on record, so none is proposed."
            ),
            regime=regime, provenance=_TRANSITION_NOTE.as_dict(),
        )

    # 4. A current-code label carrying a CrPC bail number. The commonest slip:
    #    the statute was updated and the number was not.
    if ref.statute == "BNSS" and ref.section in CRPC_BAIL_NUMBERS:
        mapped = SECTION_MAP.get(("CrPC", ref.section))
        return StatutoryFinding(
            original=ref.raw, status=POSSIBLE_MISMATCH, confidence=MEDIUM,
            reason=(
                f"Section {ref.section} is a bail provision of the CrPC, not of the BNSS. "
                "The statute label may have been changed without the section number."
            ),
            regime=regime,
            suggested=(
                _rewrite_statute_label(ref.raw, "BNSS", "BNSS", ref.section, mapped[1])
                if mapped else None
            ),
            provenance=(mapped[2] if mapped else _REPO_ASSERTION).as_dict(),
        )

    # 5. Nothing on record. Say so; assert nothing.
    return StatutoryFinding(
        original=ref.raw, status=UNKNOWN, confidence=CONF_UNKNOWN,
        reason=(
            "No verified record of this provision is held, so it could not be checked. "
            "Verify it against the governing statute before filing."
        ),
        regime=regime,
    )


def record_decision(
    audit: dict[str, Any], original: str, decision: str
) -> dict[str, Any]:
    """Stamp a lawyer's accept/reject onto the stored audit record.

    Brief, point 9: an applied correction must be a visible, traceable event.
    The original reference is retained in the record either way -- point 7 says
    "Do not overwrite the original value."
    """
    if decision not in {"ACCEPTED", "REJECTED"}:
        raise ValueError("decision must be ACCEPTED or REJECTED")
    updated = {**audit, "findings": [dict(f) for f in audit.get("findings", [])]}
    for finding in updated["findings"]:
        if finding.get("original") == original:
            finding["decision"] = decision
    return updated


def summarise(validation: StatutoryValidation) -> str | None:
    """One line for the verification note, or None when there is nothing to say."""
    flagged = [f for f in validation.findings if f.needs_review]
    if not flagged:
        return None
    return (
        f"{len(flagged)} statutory reference{'' if len(flagged) == 1 else 's'} "
        f"flagged for review. The draft was NOT modified — open the insights panel "
        "to see each suggestion and apply it if you agree."
    )
