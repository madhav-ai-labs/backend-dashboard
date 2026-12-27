"""
What a legal notice rests on, and whether the draft says so correctly.

A notice is the document this product was most confidently wrong about. The
drafting registry describes `legal_notice` as resting on law "as applicable to
the cause of action", collects no forum, and offers a free-text "Applicable
Provisions" section -- and the statutory checker, which only ever asked whether
a section matched the provision a document type is founded on, had nothing to
say about it at all. The tested draft cited section 72 of the Indian Contract
Act, which is about money paid by mistake, and nothing flagged it.

⛔ **The fix is not to declare a founding provision for a notice, because there
is no such thing.** A notice may rest on an express statutory notice
requirement, on a substantive statutory right, on a contract, on a common-law
obligation, or on more than one of those at once. Requiring every notice to
carry a provision would invent a legal requirement in order to be able to check
one, which is the failure this whole area exists to stop.

So this module asks what the notice rests on, and then validates *that*. Three
answers it keeps carefully apart, because collapsing any two of them is how a
notice ends up either over-flagged or waved through:

* **No statutory provision is required** -- a contractual demand, for example.
  Correct, complete, nothing to flag.
* **No statutory provision was identified** -- something may be required and
  nobody said. Unresolved, and reported as unresolved.
* **No legal basis was established at all** -- the notice rests on nothing that
  has been stated. That is a real gap in the document.

Reads and reports. Writes nothing, rewrites nothing.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Optional

from Backend.drafting import provisions as prov

# ---------------------------------------------------------------------------
# What kind of notice this is
# ---------------------------------------------------------------------------

STATUTORY_DEMAND = "statutory_demand"
STATUTORY_PRE_LITIGATION = "statutory_pre_litigation"
CONTRACTUAL = "contractual"
TERMINATION = "termination"
PAYMENT_DEMAND = "payment_demand"
CIVIL_RIGHTS_ASSERTION = "civil_rights_assertion"
REPLY = "reply"
OTHER_NOTICE = "other"

#: Extensible on purpose: a category this list does not name is `other`, which
#: asserts nothing, rather than being forced into the nearest label.
NOTICE_CATEGORIES: dict[str, str] = {
    STATUTORY_DEMAND: "Statutory demand notice",
    STATUTORY_PRE_LITIGATION: "Statutory notice before proceedings",
    CONTRACTUAL: "Contractual notice",
    TERMINATION: "Notice of termination or determination",
    PAYMENT_DEMAND: "Demand for payment or restitution",
    CIVIL_RIGHTS_ASSERTION: "Notice asserting a civil right or obligation",
    REPLY: "Reply to a legal notice",
    OTHER_NOTICE: "Other",
}


# ---------------------------------------------------------------------------
# The basis a notice rests on
# ---------------------------------------------------------------------------

#: How a provision figures in a notice. The distinction the brief's section 12D
#: draws, and the one the tested draft got wrong: section 72 of the Contract Act
#: is a substantive restitutionary basis and imposes no notice requirement, so
#: citing it as the provision "under" which a notice is issued misdescribes it.
REQUIRES_NOTICE = "requires_notice"
SUBSTANTIVE_RIGHT = "substantive_right"
FOUNDS_PROCEEDINGS = "founds_proceedings"
CONTRACTUAL_REQUIREMENT = "contractual_requirement"
SUPPORTING_AUTHORITY = "supporting_authority"


@dataclass(frozen=True)
class NoticeProvision:
    """A provision, and what it actually does in a notice."""

    statute: str
    section: str
    function: str
    summary: str
    conditions: str
    provenance: prov.Provenance = prov.CORROBORATED

    @property
    def mandatory(self) -> bool:
        return self.function == REQUIRES_NOTICE

    def as_dict(self) -> dict[str, Any]:
        return {
            "statute": self.statute, "section": self.section, "function": self.function,
            "summary": self.summary, "conditions": self.conditions,
            "mandatory": self.mandatory, "provenance": self.provenance.as_dict(),
        }


#: ⚠️ Four provisions, because four is what has been stated. This is not a list
#: of the notices Indian law recognises and must never be read as one -- it is
#: the handful this product has been seen to cite, with what each of them is
#: for. A provision absent from it is reported as unchecked, never as wrong.
NOTICE_PROVISIONS: dict[tuple[str, str], NoticeProvision] = {
    (p.statute, p.section): p
    for p in (
        NoticeProvision(
            "NIA", "138", REQUIRES_NOTICE,
            "Dishonour of a cheque for insufficiency of funds.",
            "The section's proviso requires a demand for payment to be made by notice "
            "in writing, and sets the periods within which the cheque must be "
            "presented, the notice given, and payment made. Those periods are "
            "conditions of taking cognizance, so a notice outside them does not serve.",
        ),
        NoticeProvision(
            "CPC", "80", REQUIRES_NOTICE,
            "Notice before suit against the Government or a public officer.",
            "Applies to a suit against the Government, or against a public officer in "
            "respect of an act purporting to be done in official capacity. The section "
            "prescribes what the notice must state and a waiting period, and provides "
            "its own exception where urgent relief is sought with the court's leave. "
            "⛔ Not every notice addressed to a government authority falls under it.",
        ),
        NoticeProvision(
            "TPA", "106", REQUIRES_NOTICE,
            "Duration and determination of certain leases by notice.",
            "Applies in the absence of a contract, local law or usage to the contrary, "
            "so the lease itself and the local law are read first. ⛔ It does not "
            "prescribe one universal notice period, and where rent-control "
            "legislation applies, determining the tenancy is not by itself a ground "
            "for recovery of possession.",
        ),
        NoticeProvision(
            "ICA", "72", SUBSTANTIVE_RIGHT,
            "Liability to repay money paid, or return a thing delivered, by mistake "
            "or under coercion.",
            "A substantive restitutionary obligation, which may support a demand for "
            "repayment. ⛔ It imposes no notice requirement, so a notice is not issued "
            "'under' it -- it is the right the notice asserts.",
        ),
    )
}


@dataclass
class LegalBasis:
    """One ground a notice rests on. A notice may rest on several at once.

    Every field the brief's section 12C asks be captured. `provision` is left
    empty for a contractual or common-law basis, which is a complete answer and
    not a missing one.
    """

    #: statute | contract | common_law | cause_of_action | none
    #:
    #: ⚠️ `none` is an ANSWER, not an absence. It is the lawyer saying this
    #: notice rests on no statutory provision, which is a complete and correct
    #: answer for a contractual demand -- and a different thing from having
    #: recorded nothing, which is what an empty `kind` means. Phase 18's lesson
    #: about an unanswered Yes/No, in the one place it decides which of the
    #: brief's three absences gets reported.
    kind: str = ""
    statute: str = ""
    section: str = ""
    contract: str = ""
    clause: str = ""
    obligation: str = ""
    cause_of_action: str = ""
    facts: str = ""
    mandatory_claimed: bool = False
    verification: str = "UNVERIFIED"

    @property
    def names_a_provision(self) -> bool:
        return bool(self.statute and self.section)

    def as_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind, "statute": self.statute, "section": self.section,
            "contract": self.contract, "clause": self.clause,
            "obligation": self.obligation, "cause_of_action": self.cause_of_action,
            "facts": self.facts, "mandatory_claimed": self.mandatory_claimed,
            "verification": self.verification,
        }


# ---------------------------------------------------------------------------
# Outcomes
# ---------------------------------------------------------------------------

VERIFIED_STATUTORY_REQUIREMENT = "VERIFIED_STATUTORY_REQUIREMENT"
VERIFIED_SUBSTANTIVE_BASIS = "VERIFIED_SUBSTANTIVE_BASIS"
VERIFIED_CONTRACTUAL_BASIS = "VERIFIED_CONTRACTUAL_BASIS"
VERIFIED_OTHER_BASIS = "VERIFIED_OTHER_BASIS"
#: The `kind` a basis carries when the lawyer answered that no statute applies.
#: ⛔ Not an empty string -- an empty `kind` means nothing was recorded, and the
#: form's own option must therefore carry a real value. It carried "" first,
#: which collided with the select's "Select..." placeholder (both keyed on the
#: value) and logged a duplicate-key warning on every drafting page.
NO_STATUTE = "none"

NO_PROVISION_REQUIRED = "NO_PROVISION_REQUIRED"
NO_PROVISION_IDENTIFIED = "NO_PROVISION_IDENTIFIED"
NO_BASIS_ESTABLISHED = "NO_BASIS_ESTABLISHED"
PROVISION_MISDESCRIBED = "PROVISION_MISDESCRIBED"
REQUIREMENT_MAY_BE_UNMET = "REQUIREMENT_MAY_BE_UNMET"
INSUFFICIENT_FACTS = "INSUFFICIENT_FACTS"
NEEDS_LEGAL_VERIFICATION = "NEEDS_LEGAL_VERIFICATION"

#: ⛔ These three are not interchangeable and the whole module turns on it.
_DISTINCT_ABSENCES = (NO_PROVISION_REQUIRED, NO_PROVISION_IDENTIFIED, NO_BASIS_ESTABLISHED)

_NEEDS_REVIEW = frozenset({
    PROVISION_MISDESCRIBED, REQUIREMENT_MAY_BE_UNMET, NO_PROVISION_IDENTIFIED,
    NO_BASIS_ESTABLISHED, INSUFFICIENT_FACTS, NEEDS_LEGAL_VERIFICATION,
})


@dataclass
class NoticeFinding:
    """One thing to tell the lawyer about the notice's legal basis."""

    status: str
    reason: str
    original: str = ""
    provenance: Optional[dict[str, Any]] = None

    @property
    def needs_review(self) -> bool:
        return self.status in _NEEDS_REVIEW

    def as_dict(self) -> dict[str, Any]:
        return {"status": self.status, "reason": self.reason,
                "original": self.original, "provenance": self.provenance}


@dataclass
class NoticeAssessment:
    category: str
    findings: list[NoticeFinding] = field(default_factory=list)

    @property
    def needs_review(self) -> bool:
        return any(f.needs_review for f in self.findings)

    def as_dict(self) -> dict[str, Any]:
        return {
            "category": self.category,
            "category_label": NOTICE_CATEGORIES.get(self.category, self.category),
            "findings": [f.as_dict() for f in self.findings],
            "needs_review": self.needs_review,
        }


# ---------------------------------------------------------------------------
# Assessment
# ---------------------------------------------------------------------------

#: A notice issued "under" a provision asserts that the provision is what
#: requires or authorises it. The cue list is deliberately narrow: a provision
#: merely *mentioned* in the body is supporting authority, not a claimed basis.
_UNDER_RE = re.compile(
    r"(?:notice|demand)\s+(?:is\s+)?(?:hereby\s+)?(?:issued|given|served)?\s*"
    r"under\s+(?:the\s+provisions\s+of\s+)?[Ss]ections?\s*"
    r"(?P<section>\d{1,3}[A-Z]?(?:\((?:\d+|[ivxlc]{1,4}|[a-z]{1,3})\))*)",
    re.IGNORECASE,
)


def assess(
    text: str,
    *,
    category: str = OTHER_NOTICE,
    bases: Optional[list[LegalBasis]] = None,
    is_reply: bool = False,
    original_notice_bases: Optional[list[LegalBasis]] = None,
) -> NoticeAssessment:
    """What this notice rests on, and whether the draft describes it correctly.

    `bases` is what the lawyer stated on the form. An empty list is a real
    state, and which of the three absences it is depends on the category -- a
    contractual demand needs no provision, while a statutory demand that names
    none has not been checked against the requirement it claims to meet.
    """
    result = NoticeAssessment(category=category)
    stated = [_as_basis(b) for b in (bases or [])]

    # 1. A provision the draft says the notice is issued under, checked against
    #    what that provision actually does.
    for ref in _references(text):
        known = NOTICE_PROVISIONS.get(ref)
        if known is None:
            continue
        if known.function in (SUBSTANTIVE_RIGHT, SUPPORTING_AUTHORITY):
            result.findings.append(NoticeFinding(
                status=PROVISION_MISDESCRIBED,
                original=f"section {ref[1]} {ref[0]}",
                reason=(
                    f"The notice states that it is issued under section {ref[1]} of the "
                    f"{prov.named(ref[0])}. {known.summary} {known.conditions} State it as the right "
                    "the notice asserts rather than as the provision requiring the "
                    "notice, or cite the provision that does require one."
                ),
                provenance=known.provenance.as_dict(),
            ))
        elif known.function == REQUIRES_NOTICE:
            result.findings.append(NoticeFinding(
                status=VERIFIED_STATUTORY_REQUIREMENT,
                original=f"section {ref[1]} {ref[0]}",
                reason=(
                    f"{known.summary} {known.conditions} Confirm each condition is met on "
                    "these facts before the notice goes out."
                ),
                provenance=known.provenance.as_dict(),
            ))

    # 2. What the lawyer stated the basis to be.
    result.findings.extend(_basis_findings(stated, category))

    # 3. A reply answers a notice; it does not inherit its grounds.
    if is_reply:
        # ⚠️ Coerced like `bases`. The original notice's grounds arrive from the
        # stored facts as plain dicts, and `_reply_finding` reads the dataclass's
        # `names_a_provision` -- so without this a reply raised AttributeError
        # inside the validator and took the whole draft's check with it.
        result.findings.append(_reply_finding(
            stated, [_as_basis(b) for b in (original_notice_bases or [])]))

    return result


def _as_basis(value: Any) -> LegalBasis:
    """Accept a `LegalBasis` or the plain dict the router and the audit record
    carry, so the stored facts round-trip without a second shape."""
    if isinstance(value, LegalBasis):
        return value
    data = dict(value or {})
    return LegalBasis(**{k: data[k] for k in data if k in LegalBasis.__annotations__})


def _references(text: str) -> list[tuple[str, str]]:
    """(statute, section) pairs this notice claims to be issued under.

    Reuses the statutory extractor so there is one way of reading a citation in
    this product, then keeps only those in an "issued under" frame.
    """
    from Backend.drafting import statutory

    out: list[tuple[str, str]] = []
    for ref in statutory.extract_references(text):
        window = text[max(0, ref.start - 70): ref.end].lower()
        if "under" in window and ("notice" in window or "demand" in window):
            out.append((ref.statute, ref.section))
    return out


def _basis_findings(stated: list[LegalBasis], category: str) -> list[NoticeFinding]:
    """The three absences, told apart."""
    if not stated:
        # ⚠️ `OTHER_NOTICE` belongs HERE and not in the fall-through below, which
        # says "its kind was not stated" -- false of a notice whose kind the
        # lawyer stated as Other. The honest reading of "some other kind, and
        # nothing recorded" is that nothing has been written down, which is
        # NO_BASIS_ESTABLISHED. The fall-through is for a category this module
        # does not know at all.
        if category in (CONTRACTUAL, TERMINATION, PAYMENT_DEMAND,
                        CIVIL_RIGHTS_ASSERTION, OTHER_NOTICE):
            return [NoticeFinding(
                status=NO_BASIS_ESTABLISHED,
                reason=(
                    "No legal basis has been stated for this notice. "
                    + ("A notice of this kind commonly rests on a contract or on a "
                       "right at law rather than on a statutory notice provision, so "
                       "naming no provision is not itself a defect -- but "
                       if category != OTHER_NOTICE else
                       "Whether a provision is required depends on what the notice "
                       "is for, which was not recorded either -- and ")
                    + "naming no basis at all leaves the notice resting on nothing "
                    "that has been written down."
                ),
            )]
        if category in (STATUTORY_DEMAND, STATUTORY_PRE_LITIGATION):
            return [NoticeFinding(
                status=NO_PROVISION_IDENTIFIED,
                reason=(
                    "This notice is marked as a statutory notice, and no provision has "
                    "been named. Which provision requires it decides what the notice "
                    "must contain and by when it must be served, and neither could be "
                    "checked. Name the provision, or change the kind of notice."
                ),
            )]
        return [NoticeFinding(
            status=NO_PROVISION_IDENTIFIED,
            reason=(
                "No legal basis has been recorded for this notice and its kind was not "
                "stated, so whether a provision is required could not be determined. "
                "This is not a finding that one is missing."
            ),
        )]

    findings: list[NoticeFinding] = []
    for basis in stated:
        if basis.names_a_provision:
            known = NOTICE_PROVISIONS.get((basis.statute, basis.section))
            if known is None:
                findings.append(NoticeFinding(
                    status=NEEDS_LEGAL_VERIFICATION,
                    original=f"section {basis.section} {basis.statute}",
                    reason=(
                        f"Section {basis.section} of the {prov.named(basis.statute)} is recorded as "
                        "this notice's basis. Nothing is held about what that provision "
                        "does, so whether it requires a notice, creates the right "
                        "asserted, or merely supports it was not checked."
                    ),
                ))
                continue
            if basis.mandatory_claimed and not known.mandatory:
                findings.append(NoticeFinding(
                    status=PROVISION_MISDESCRIBED,
                    original=f"section {basis.section} {basis.statute}",
                    reason=(
                        f"This notice is recorded as being required by section "
                        f"{basis.section} of the {prov.named(basis.statute)}. {known.summary} "
                        f"{known.conditions}"
                    ),
                    provenance=known.provenance.as_dict(),
                ))
                continue
            findings.append(NoticeFinding(
                status=(VERIFIED_STATUTORY_REQUIREMENT if known.mandatory
                        else VERIFIED_SUBSTANTIVE_BASIS),
                original=f"section {basis.section} {basis.statute}",
                reason=f"{known.summary} {known.conditions}",
                provenance=known.provenance.as_dict(),
            ))
        elif basis.contract or basis.clause:
            findings.append(NoticeFinding(
                status=VERIFIED_CONTRACTUAL_BASIS,
                reason=(
                    "The notice rests on the agreement between the parties"
                    + (f" ({basis.contract}" if basis.contract else "")
                    + (f", {basis.clause})" if basis.clause and basis.contract
                       else ")" if basis.contract else "")
                    + ". No statutory provision is required for a notice given under a "
                    "contract, and none is asserted."
                ),
            ))
        elif basis.obligation or basis.cause_of_action:
            findings.append(NoticeFinding(
                status=VERIFIED_OTHER_BASIS,
                reason=(
                    "The notice rests on an obligation stated in words rather than on a "
                    "statutory provision, which is a complete basis for a notice of this "
                    "kind. Nothing about it was checked against any statute."
                ),
            ))
        elif basis.kind == NO_STATUTE:
            # ⚠️ The lawyer ANSWERED that no statute applies. That is not the
            # same as the branch below, where a basis was opened and left empty,
            # and the two must not report the same thing -- one is a settled
            # answer and the other is an unfinished form.
            findings.append(NoticeFinding(
                status=NO_PROVISION_REQUIRED,
                reason=(
                    "No statutory provision is relied upon for this notice, and that is "
                    "recorded as the answer rather than as a blank. Nothing further "
                    "about the provision was checked, because none is asserted."
                ),
            ))
        else:
            findings.append(NoticeFinding(
                status=INSUFFICIENT_FACTS,
                reason=(
                    "A legal basis was added for this notice but left empty, so there is "
                    "nothing to check."
                ),
            ))

    if (category in (CONTRACTUAL, TERMINATION, PAYMENT_DEMAND)
            and not any(b.names_a_provision for b in stated)):
        findings.append(NoticeFinding(
            status=NO_PROVISION_REQUIRED,
            reason=(
                "This notice names no statutory provision, and a notice of this kind "
                "does not require one. Recorded so that the absence reads as a settled "
                "answer rather than as something nobody got to."
            ),
        ))
    return findings


def _reply_finding(stated: list[LegalBasis],
                   original: list[LegalBasis]) -> NoticeFinding:
    """A reply's own basis, kept apart from the notice it answers."""
    if not original:
        return NoticeFinding(
            status=NO_PROVISION_IDENTIFIED,
            reason=(
                "This is a reply, and the grounds asserted in the notice it answers were "
                "not recorded. A reply is checked against what was alleged, so without "
                "the original's grounds only the reply's own basis can be read."
            ),
        )
    shared = {(b.statute, b.section) for b in stated if b.names_a_provision}
    theirs = {(b.statute, b.section) for b in original if b.names_a_provision}
    added = shared - theirs
    if added:
        return NoticeFinding(
            status=VERIFIED_OTHER_BASIS,
            reason=(
                "This reply relies on a provision the original notice did not, which a "
                "reply may properly do. The original notice's grounds are kept as they "
                "were asserted and are not merged with the reply's."
            ),
        )
    return NoticeFinding(
        status=VERIFIED_OTHER_BASIS,
        reason=(
            "This reply answers the grounds asserted in the notice, and adds none of its "
            "own. The two sets of grounds are recorded separately."
        ),
    )
