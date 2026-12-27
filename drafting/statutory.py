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

from Backend.drafting import provisions as prov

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
# Added 27 Dec 2026. The brief asks that a genuine legal error, a permissible
# mixed-code combination and an unresolved question be three different answers,
# so each gets its own state rather than being collapsed into MISMATCH.
# ⚠️ None of these crosses the seam to the frontend: `as_insights` renders a
# finding into a card and `_STATUS_LABEL` turns the state into prose, so adding
# a state needs no frontend change. Verified by grep before adding them.
ROLE_ERROR = "ROLE_ERROR"
ROLE_UNRESOLVED = "ROLE_UNRESOLVED"
TRANSITION_UNRESOLVED = "TRANSITION_UNRESOLVED"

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


# Provenance and every table of statutory knowledge now live in `provisions.py`,
# so there is one copy of a section number in this product rather than one per
# module that needs it. Re-exported here because callers and suites refer to
# `statutory.Provenance` and `statutory.SECTION_MAP`, and renaming a public
# surface is not what this change is for.
Provenance = prov.Provenance

_REPO_ASSERTION = prov.REPO_ASSERTION
#: Stated by the advocate who tested the product against a real paper book on
#: 23 Dec 2026 (`LAWYER_TEST_5_DRAFTING.md`, finding D1), which names both the
#: wrong provision each template cited and the right one. A practitioner's
#: written statement is a better source than this codebase had for any of it --
#: but it is still not the bare Act, so `verified` stays False and every
#: finding built on it says "confirm before filing".
#: ⚠️ And one of its statements is wrong -- see `_ROLE_CORRECTION` below.
_LAWYER_REPORT = prov.LAWYER_REPORT
_TRANSITION_NOTE = prov.TRANSITION_NOTE
_CORROBORATED = prov.CORROBORATED


# ---------------------------------------------------------------------------
# Mapping table
# ---------------------------------------------------------------------------

# (legacy statute, legacy section) -> (current statute, current section, provenance)
#
# Deliberately tiny. Only correspondences this repository already relied on are
# present; the rest of the code is expected to return UNKNOWN rather than grow
# this table by inference.
#: Projected from `provisions.CORRESPONDENCES`, which is the real table and
#: carries the eight fields the brief requires per mapping -- the proceeding, the
#: forum, the conditions of applicability, the source, the verification status
#: and whether a person has to confirm it. This projection keeps the shape every
#: existing caller reads. ⛔ Do not add a row here; add a `Correspondence`.
SECTION_MAP: dict[tuple[str, str], tuple[str, str, Provenance]] = {
    (c.old_statute, c.old_section): (c.new_statute, c.new_section, c.provenance)
    for c in prov.CORRESPONDENCES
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

# What a document of a given type, before a given forum, is founded on. The
# table itself is `provisions.FOUNDING`; this module asks it and never holds a
# second copy. `None` means nothing is asserted, so validation stays silent
# rather than inventing an expectation.
#
# ⚠️ Four templates declared a provision before 27 Dec 2026 and seven do now,
# because three of them (discharge, criminal appeal, criminal revision) were
# never missing the knowledge -- the registry's own prose already named their
# CrPC provisions and each already carried a forum list. What was missing was
# the forum-to-provision table, which is why they are in `provisions.FOUNDING`
# keyed by forum rather than declared flat.
EXPECTED_PROVISION = prov.FOUNDING

#: Templates deliberately left out, with the reason: `provisions.FOUNDING_OMITTED`.
#: A missing entry means validation stays silent, which is the safe direction --
#: but silence for an unexamined reason is how 28 of 31 templates came to assert
#: nothing at all, so the reason is written down beside the table.
TEMPLATES_WITHOUT_PROVISION_REASON = "see provisions.FOUNDING_OMITTED"


def expected_for(template_key: str, forum: str | None) -> Optional[dict[str, Any]]:
    """The provision a document of this type is expected to cite, or None.

    Returning None is a real answer: it means no expectation is asserted for
    this document, so a reference in it can only be VERIFIED_MATCH-by-absence
    or UNKNOWN, never MISMATCH. Format spec section 35 wants the system to know
    the provision from the document type -- but only where it actually does.

    The dict shape is kept because `drafting_router._provision_instruction()`
    and `statutory_check` both read it.
    """
    found = prov.founding_for(template_key, forum)
    if found is None:
        return None
    return {
        "statute": found.statute,
        "section": found.section,
        "role": found.role,
        "sub_clause_open": found.sub_clause_open,
        "read_with": found.read_with,
        "note": found.note,
        "provenance": found.provenance,
    }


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
        return self.status in {MISMATCH, POSSIBLE_MISMATCH, UNKNOWN, REQUIRES_LAWYER_REVIEW,
                               ROLE_ERROR, ROLE_UNRESOLVED, TRANSITION_UNRESOLVED}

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
    #: A notice's legal basis, where the document is a notice. `None` for every
    #: other document type, which is not the same as an empty assessment.
    notice: Optional[dict[str, Any]] = None
    #: Which rent-control law governs, where the document is an eviction
    #: petition. `None` elsewhere.
    tenancy: Optional[dict[str, Any]] = None

    @property
    def status(self) -> str:
        if any(f.status in (MISMATCH, ROLE_ERROR) for f in self.findings):
            return REQUIRES_LAWYER_REVIEW
        if any(f.needs_review for f in self.findings):
            return REQUIRES_LAWYER_REVIEW
        if (self.notice or {}).get("needs_review") or (self.tenancy or {}).get("needs_review"):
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
            "notice": self.notice,
            "tenancy": self.tenancy,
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
                "severity": (
                    "warning"
                    if finding.status in (MISMATCH, POSSIBLE_MISMATCH, ROLE_ERROR)
                    else "info"
                ),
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
        cards.extend(self._basis_cards())
        return cards

    def _basis_cards(self) -> list[dict[str, Any]]:
        """The notice and tenancy findings, as cards in the same panel.

        ⚠️ Never with a `replacement`. Both resolvers answer questions about
        which law governs, and the answer to "this petition should plead under
        another Act" is not a string substitution a lawyer can press Apply on --
        offering one would be the silent rewrite this whole module exists to
        refuse. `SuggestionCard` renders a card with no `replacement` as a note,
        which is the right shape for it.
        """
        cards: list[dict[str, Any]] = []
        for label, block in (("notice", self.notice), ("tenancy", self.tenancy)):
            for index, finding in enumerate((block or {}).get("findings", [])):
                status = str(finding.get("status", ""))
                reason = str(finding.get("reason", ""))
                if not reason:
                    continue
                flagged = status.startswith(("WRONG", "NO_", "REQUIREMENT", "PROVISION",
                                             "INSUFFICIENT", "NEEDS", "JURISDICTION",
                                             "REGIME_NOT", "FORUM"))
                cards.append({
                    "id": f"statutory-{label}-{index}-{status.lower()}",
                    "kind": "clause",
                    "source": "rule",
                    "severity": "warning" if flagged else "info",
                    "confidence": MEDIUM if not flagged else LOW,
                    "title": ("The legal basis of this notice"
                              if label == "notice" else "Which law governs this eviction"),
                    "body": reason,
                    "anchor": str(finding.get("original") or ""),
                })
        return cards


_STATUS_LABEL = {
    MISMATCH: "does not match this document type",
    POSSIBLE_MISMATCH: "may be incorrect",
    LEGACY_REFERENCE: "legacy provision, preserved",
    UNKNOWN: "could not be verified",
    REQUIRES_LAWYER_REVIEW: "requires review",
    ROLE_ERROR: "is the wrong kind of provision for this",
    ROLE_UNRESOLVED: "could not be placed in the document",
    TRANSITION_UNRESOLVED: "which code applies was not resolved",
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


#: Documents that rest on no founding provision at all, and whose legal basis
#: is therefore a different question. `notices.assess` answers it.
NOTICE_TEMPLATES = frozenset({"legal_notice", "reply_to_legal_notice"})

#: Documents governed by State legislation, where the governing Act follows from
#: where the property is. `tenancy.assess` answers it.
TENANCY_TEMPLATES = frozenset({"eviction_petition"})


def validate(
    text: str,
    *,
    template_key: str,
    regime: str = REGIME_UNKNOWN,
    forum: str | None = None,
    facts: Optional[dict[str, Any]] = None,
) -> StatutoryValidation:
    """Validate every statutory reference in a draft. Returns findings only.

    The draft text is not touched, returned, or modified. Callers that want the
    draft get it from the model output they already hold.

    ⚠️ `facts` carries what the form collected -- the State for an eviction, the
    kind of notice and its stated grounds for a notice. There is deliberately
    ONE entry point: a second validator called from its own place in the router
    is how a check quietly stops running on one of two paths, which this file's
    own `_finalise_generate` comment records happening before.
    """
    result = StatutoryValidation(regime=regime)
    given = facts or {}

    if template_key in NOTICE_TEMPLATES:
        from Backend.drafting import notices

        result.notice = notices.assess(
            text,
            category=given.get("notice_category") or notices.OTHER_NOTICE,
            bases=given.get("notice_bases"),
            is_reply=(template_key == "reply_to_legal_notice"),
            original_notice_bases=given.get("original_notice_bases"),
        ).as_dict()

    if template_key in TENANCY_TEMPLATES:
        from Backend.drafting import tenancy

        result.tenancy = tenancy.assess(
            text,
            state=given.get("property_state"),
            property_class=given.get("property_class"),
            ground=given.get("eviction_ground"),
            regime=given.get("eviction_regime"),
            forum=forum,
            exemption_facts=given.get("exemption_facts", ""),
        ).as_dict()
    expected = expected_for(template_key, forum)
    rests_on = prov.founding_role(template_key)

    for ref in extract_references(text):
        result.findings.append(_validate_one(
            ref, regime=regime, expected=expected,
            cited=cited_role(text, ref),
            rests_on=rests_on,
        ))
    return result


# ---------------------------------------------------------------------------
# What a reference is doing in its own sentence
# ---------------------------------------------------------------------------

#: A document refers to a provision in one of two ways that matter: as the power
#: it is itself made under, or as the offence alleged. Everything else is
#: unresolved, and unresolved is reported rather than guessed.
FRAME_FOUNDING = "founding"
FRAME_OFFENCE = "offence"
FRAME_UNRESOLVED = "unresolved"

#: ⛔ `_same_code_family` USED TO BE HERE and is deliberately gone. It asked
#: whether two statute labels named the same code across the 2024 transition,
#: and it was the universal gate on the expectation check. It got the common
#: case right for the wrong reason: it let "Section 302 IPC" stand in a bail
#: application because IPC and BNSS are different families -- not because the
#: offence charged is a legitimate thing for a bail application to name. Being
#: right for the wrong reason, it could not tell "Section 318(4) BNS" cited as
#: THE OFFENCE (correct) from the same provision cited as THE POWER TO GRANT
#: BAIL (the foundational error finding D1 describes), and it would refuse a
#: legitimately mixed-code document had the families lined up differently. The
#: replacement asks what the reference is DOING, which is the question.
_FOUNDING_CUES: tuple[str, ...] = (
    "application under", "applications under", "application u/s",
    "petition under", "petitions under", "petition u/s",
    "appeal under", "appeals under", "appeal u/s",
    "revision under", "revision petition under",
    "complaint under", "complaints under",
    "notice under", "notices under",
    "discharge under", "discharged under",
    "bail under", "released under", "release under",
    "filed under", "preferred under", "made under", "moved under",
    "brought under", "instituted under", "invoking section", "invoking the provisions",
    "read with section",
)
_OFFENCE_CUES: tuple[str, ...] = (
    "charged under", "charge under", "charges under",
    "charge-sheeted under", "chargesheeted under", "charge sheeted under",
    "accused under", "offence under", "offences under", "punishable under",
    "convicted under", "conviction under", "registered under", "booked under",
    "fir under", "f.i.r. under", "case under", "crime under",
    "alleged under", "indicted under", "framed under", "committed under",
    "offence of", "offences of",
)

#: How far back to look for a cue. Long enough for "an application under
#: section ...", short enough that the cue belongs to THIS reference and not to
#: the sentence before it.
_FRAME_WINDOW = 90


def cited_role(text: str, ref: StatutoryReference) -> str:
    """Whether this reference is the power invoked or the offence alleged.

    Reads the words immediately before the reference and takes the NEAREST cue,
    so "Application under Section 483 BNSS in FIR No. 12 registered under
    Section 302 IPC" resolves each of its two references differently -- which is
    the whole point, and is why a mixed-code document is accepted.
    """
    if ref.start <= 0:
        return FRAME_UNRESOLVED
    window = text[max(0, ref.start - _FRAME_WINDOW): ref.start].lower()
    founding_at = _last_cue(window, _FOUNDING_CUES)
    offence_at = _last_cue(window, _OFFENCE_CUES)
    if founding_at < 0 and offence_at < 0:
        return FRAME_UNRESOLVED
    return FRAME_FOUNDING if founding_at >= offence_at else FRAME_OFFENCE


def _last_cue(window: str, cues: tuple[str, ...]) -> int:
    """Where the nearest cue ENDS, or -1. Word-boundaried at the front.

    ⛔ The boundary is not decoration and this cost a false flag. "discharge
    under" CONTAINS "charge under", which is an offence cue, and the inner match
    starts later -- so a correct "discharge under Section 250 of the BNSS" was
    read as naming the offence charged and reported as the wrong kind of
    provision. Rejecting a match whose preceding character is a letter is what
    separates the two. "discharged under" over "charged under" is the same
    collision, and "released under" over "lease" would be another.
    """
    best = -1
    for cue in cues:
        start = 0
        while True:
            at = window.find(cue, start)
            if at < 0:
                break
            previous = window[at - 1] if at > 0 else " "
            if not (previous.isalpha() or previous == "-"):
                best = max(best, at + len(cue))
            start = at + 1
    return best



def _looks_like_a_stale_bail_number(ref: StatutoryReference,
                                   rests_on: str | None) -> bool:
    """A current-code label carrying what is probably an old bail number.

    ⛔ The bare number test was wrong and produced a false flag on correct
    drafting. 436 to 439 are the CrPC's bail provisions, so "Section 438 BNSS"
    in a bail application is very likely a statute label updated without the
    number -- but **438 and 439 are also real BNSS provisions**, the
    calling-for-records and order-of-inquiry provisions of its revision
    chapter. So "revision under Section 438 of the BNSS" is correct drafting,
    and the heuristic reported it as a stale bail number.

    ⚠️ The first repair was to defer wherever a provision record is held, and
    `statutory_check` rejected it: that silenced the heuristic for "Section 439
    BNSS" in a BAIL application too, where "the label was changed without the
    number" is exactly the right thing to say and better than a bare section
    mismatch. The same number is a stale bail number in one document and a
    correct revision provision in another, so the question is not what the
    number is -- it is what the DOCUMENT rests on.
    """
    if ref.statute not in CURRENT_STATUTES or ref.section not in CRPC_BAIL_NUMBERS:
        return False
    if rests_on == prov.ROLE_BAIL:
        return True
    return prov.provision(ref.statute, ref.section) is None

def _role_finding(
    ref: StatutoryReference,
    *,
    cited: str,
    regime: str,
    expected: Optional[dict[str, Any]],
    rests_on_procedure: bool,
) -> Optional[StatutoryFinding]:
    """A provision used as the wrong kind of provision.

    Both directions, as the brief requires: a penal provision standing where the
    power invoked belongs, and a procedural provision standing where the offence
    belongs. Returns None when nothing is known about the provision's kind, or
    when the frame could not be resolved -- an unresolved frame is not an error.
    """
    kind = prov.kind_of(ref.statute, ref.section)
    if kind is None:
        return None

    if cited == FRAME_FOUNDING and kind == prov.PENAL and rests_on_procedure:
        tail = ""
        if expected:
            tail = (
                f" A document of this type, before this forum, is founded on section "
                f"{expected['section']} {prov.named(expected['statute'])}."
            )
        return StatutoryFinding(
            original=ref.raw, status=ROLE_ERROR, confidence=MEDIUM,
            reason=(
                f"The {prov.named(ref.statute)} is a penal code, so section {ref.section} of it "
                "states an offence. This document cites it as the provision the "
                "document is itself made under, and an offence is not a power a court "
                f"exercises.{tail} The offence may still be correct where the document "
                "names the charge; check which was meant before filing."
            ),
            regime=regime, provenance=prov.STATUTE_NATURE.as_dict(),
        )

    if cited == FRAME_OFFENCE and kind == prov.PROCEDURAL:
        return StatutoryFinding(
            original=ref.raw, status=ROLE_ERROR, confidence=MEDIUM,
            reason=(
                f"The {prov.named(ref.statute)} is a procedural code, so section {ref.section} of it "
                "confers a power or prescribes a procedure. This document cites it as "
                "the offence alleged, and no offence is created by it. Check which "
                "provision states the offence before filing."
            ),
            regime=regime, provenance=prov.STATUTE_NATURE.as_dict(),
        )
    return None


def _comparable(ref: StatutoryReference, expected: dict[str, Any], cited: str) -> bool:
    """Whether the expectation check has anything to say about this reference.

    ⚠️ This is what replaced the code-family gate, and the three branches are
    each load-bearing:

    * An OFFENCE frame is never compared against the founding provision. The
      offence charged is not the power invoked, whatever code either sits in.
    * A FOUNDING frame always is. That is the citation the expectation is about.
    * With no frame cue at all, compare only where the reference is the same
      KIND of law as the provision the document is founded on -- so a bare
      "Section 302 IPC" in a bail application is left alone (penal against
      procedural) while a bare "Section 43A CrPC" is examined (procedural
      against procedural), which is the case phase 19 existed to fix. Where
      neither kind is known, as for most civil Acts, fall back to the statute
      label matching, which is what keeps "section 30 of the Hindu Marriage
      Act" comparable against section 13 of the same Act.
    """
    if cited == FRAME_OFFENCE:
        return False
    if cited == FRAME_FOUNDING:
        return True
    ref_kind = prov.kind_of(ref.statute, ref.section)
    want_kind = prov.kind_of(expected["statute"], expected["section"])
    if ref_kind and want_kind:
        return ref_kind == want_kind
    return ref.statute == expected["statute"]


def _expectation_finding(
    ref: StatutoryReference,
    expected: dict[str, Any],
    regime: str,
    cited: str = FRAME_UNRESOLVED,
    rests_on: str | None = None,
) -> Optional[StatutoryFinding]:
    """Compare one reference against the provision this document is founded on.

    Returns None when this check has nothing to say about the reference -- see
    `_comparable`, which decides that by the role the reference plays rather
    than by the names of the two enactments.
    """
    if not _comparable(ref, expected, cited):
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
    if _looks_like_a_stale_bail_number(ref, rests_on):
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
                    f"Section {want_section} {prov.named(want_statute)} is the provision this document "
                    "type is founded on, and this is a sub-clause of it. Which sub-clause "
                    "applies depends on the ground pleaded, and that was not checked. "
                    "Confirm the sub-clause against the ground before filing."
                ),
                regime=regime, provenance=expected["provenance"].as_dict(),
            )
        return StatutoryFinding(
            original=ref.raw, status=MISMATCH, confidence=MEDIUM,
            reason=(
                f"This document type is founded on section {want_section} {prov.named(want_statute)}, "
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
                f"The legacy equivalent of section {want_section} {prov.named(want_statute)}, which is "
                "the provision this document type is founded on."
            ),
            regime=regime, provenance=counterpart[2].as_dict(),
        )
    return StatutoryFinding(
        original=ref.raw, status=POSSIBLE_MISMATCH, confidence=LOW,
        reason=(
            f"This document type is founded on section {want_section} {prov.named(want_statute)}. The "
            f"draft cites section {ref.section} of the {prov.named(ref.statute)}, and no verified "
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
    cited: str = FRAME_UNRESOLVED,
    rests_on: str | None = None,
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
    #    ⚠️ The ROLE check runs first, because a provision of the wrong KIND is
    #    a worse error than a provision of the wrong number and diagnosing it as
    #    the latter sends the lawyer looking in the wrong place. "Discharge
    #    under Section 303(2) of the BNS" is not a discharge provision with the
    #    wrong number -- it is an offence, cited as the power to discharge.
    role_found = _role_finding(ref, cited=cited, regime=regime, expected=expected,
                               rests_on_procedure=rests_on in prov.REMEDY_ROLES)
    if role_found is not None:
        return role_found

    if expected:
        found = _expectation_finding(ref, expected, regime, cited, rests_on)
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
                f"A {prov.named(ref.statute)} provision cited in a proceeding that appears to be "
                f"governed by the {prov.named(STATUTE_MAP.get(ref.statute, 'current code'))}. No verified "
                "correspondence for this section is on record, so none is proposed."
            ),
            regime=regime, provenance=_TRANSITION_NOTE.as_dict(),
        )

    # 4. A current-code label carrying a CrPC bail number. The commonest slip:
    #    the statute was updated and the number was not.
    if _looks_like_a_stale_bail_number(ref, rests_on):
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
