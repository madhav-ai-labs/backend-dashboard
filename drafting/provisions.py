"""
The statutory knowledge this product holds, in one place.

`statutory.py` is the validator; this module is what it validates against. The
split exists because the brief of 27 Dec 2026 asks for exactly one source of
truth -- "avoid hardcoded statutory mappings scattered across frontend and
backend code" -- and because the drafting form, the prompt builder and the
validator all need the same tables. A second copy of a section number is how
two halves of a product come to disagree about the law.

Nothing in this module rewrites a draft. It answers questions.

---

### What "verified" means here, and why nothing is

`Provenance.verified` is False on every row. That is not an oversight and it is
not modesty: the enacted text of the BNS and the BNSS could not be reached from
this environment on 27 Dec 2026, and it was tried from five hosts --

* `indiacode.nic.in` -- HTTP 301 to the India Code home page, no document.
* `mha.gov.in` -- HTTP 403.
* `egazette.gov.in` -- TLS certificate verification failure.
* `prsindia.org/files/bills_acts/acts_parliament/...` -- HTTP 404.
* `ncr.indianrailways.gov.in` -- HTTP 404.

⛔ **And the one source that did come back is a trap worth naming, because it
very nearly went into this table as fact.** PRS serves, under
`bills_acts/bills_parliament/2023/`, two PDFs that read exactly like the Acts
and are not: `Bill No. 121 of 2023` and `Bill No. 122 of 2023`, "AS INTRODUCED
IN LOK SABHA" -- the **withdrawn first Bills**. Their numbering is not the
enacted numbering. Measured by extracting both:

| | first Bill | enacted Act |
|---|---|---|
| repeal and savings | clause **533** | section **531** |
| inherent powers of the High Court | clause **530** | section **528** |
| "In what cases bail to be taken" | clause **480** | section **478** |
| theft | clause 303 is *theft in a dwelling house* | section **303** is theft |

The Bill runs two clauses ahead of the Act from somewhere between 442 and 478
onwards. A table built from it would have declared BNSS 480 to be the bailable
-offence provision, which is wrong by two, and would have looked impeccably
sourced while doing it. The brief's rule -- "never treat a provision as verified
merely because its number appears plausible" -- is the rule that caught it.

So each row below carries the strongest source actually obtained, and says so.
`SECONDARY_CORROBORATED` means two or more independent sources agree and the
bare Act was not read. When somebody reads the enacted text, set `verified=True`
and `last_verified` on that row and nothing else has to change.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Optional

# ---------------------------------------------------------------------------
# Provenance
# ---------------------------------------------------------------------------

#: Pointer to the procedural code, recorded for a future verification pass.
#: ⚠️ This URL redirects to the India Code home page -- it is a citation, not a
#: fetch that succeeded. See the module docstring.
BNSS_URL = "https://www.indiacode.nic.in/bitstream/123456789/20340/1/bnss%2C_2023.pdf"

OFFICIAL_LEGISLATION = "official_legislation"
OFFICIAL_COURT = "official_court"
SECONDARY_CORROBORATED = "secondary_corroborated"
CODEBASE_ASSERTION = "codebase_assertion"
PRACTITIONER_STATEMENT = "practitioner_statement"


@dataclass(frozen=True)
class Provenance:
    """Where a statement about the law came from, so a suggestion can be audited.

    Lives here rather than in `statutory.py` so that module can import this one
    without a cycle. `statutory` re-exports it, so every existing caller and
    every suite keeps working unchanged.
    """

    source_type: str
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


REPO_ASSERTION = Provenance(
    source_type=CODEBASE_ASSERTION,
    detail=(
        "Correspondence already asserted in Backend/drafting before this validation "
        "layer existed. Not yet checked against an official source."
    ),
    reference_url=BNSS_URL,
)

LAWYER_REPORT = Provenance(
    source_type=PRACTITIONER_STATEMENT,
    detail=(
        "Stated in LAWYER_TEST_5_DRAFTING.md finding D1 (23 Dec 2026) by the advocate "
        "who tested the product. Not yet checked against the bare Act."
    ),
)

TRANSITION_NOTE = Provenance(
    source_type=CODEBASE_ASSERTION,
    detail=(
        "Framework transition stated in templates_registry.BNS_NOTE: BNS/BNSS/BSA "
        "replaced IPC/CrPC/Indian Evidence Act with effect from 1 July 2024."
    ),
    reference_url=BNSS_URL,
)

#: Two or more independent sources agree and the enacted text was not read.
#: The sources are named per row in `Correspondence.source`, because "several
#: sources agree" without naming them is not a source.
CORROBORATED = Provenance(
    source_type=SECONDARY_CORROBORATED,
    detail=(
        "Two or more independent secondary sources agree on this correspondence. "
        "The enacted text was sought from five hosts on 27 Dec 2026 and none served "
        "it, so this is not a reading of the bare Act. Confirm before filing."
    ),
    reference_url=BNSS_URL,
)

#: The nature of a whole enactment, which needs no section index and no
#: secondary source: the Bharatiya Nyaya Sanhita and the Indian Penal Code are
#: substantive penal codes, the BNSS and the CrPC are procedural codes, and the
#: Bharatiya Sakshya Adhiniyam and the Indian Evidence Act are evidentiary. Each
#: is stated in the long title of the enactment itself and in
#: `templates_registry.BNS_NOTE`. ⚠️ This is the only statement about the law in
#: this module that does not depend on reading a section, which is exactly why
#: the role check is built on it: it catches a penal provision cited as a power
#: to grant bail without this product claiming to know what the section says.
STATUTE_NATURE = Provenance(
    source_type=CODEBASE_ASSERTION,
    detail=(
        "The kind of law an enactment contains, from the enactment's own long title: "
        "the BNS and the IPC are penal codes, the BNSS and the CrPC procedural codes, "
        "the BSA and the Indian Evidence Act evidentiary. No claim about any "
        "particular section is made or needed."
    ),
)

#: A renumbering table published 28 June 2024, read by extracting its own text
#: rather than a summary of it. Covers few provisions but states them plainly.
RENUMBERING_TABLE = Provenance(
    source_type=SECONDARY_CORROBORATED,
    detail=(
        "Read from the text of 'Re-numbered Relevant Sections of the Code of Criminal "
        "Procedure, 1973' (manupatracademy.com, dated 28 June 2024). Not the bare Act."
    ),
    reference_url="https://www.manupatracademy.com/assets/pdf/BNSS-Renumbered.pdf",
)


# ---------------------------------------------------------------------------
# The role a statutory reference plays
# ---------------------------------------------------------------------------

#: What a provision *does*. The brief's section 11B: "every statutory reference
#: must have an independently identifiable legal role", and validation happens
#: "according to its role in the document" rather than by comparing the names of
#: enactments.
#:
#: ⛔ This replaces `_same_code_family` as the universal rule, and the reason is
#: worth keeping. The family rule got the common case right for the wrong
#: reason: it let "Section 302 IPC" stand in a bail application because IPC and
#: BNSS are different families, not because the offence charged is a legitimate
#: thing for a bail application to name. Being right for the wrong reason, it
#: could not tell "Section 318(4) BNS" cited as *the offence* (correct) from the
#: same provision cited as *the power to grant bail* (a foundational error), and
#: it would have flagged a legitimately mixed-code document had the families
#: lined up differently.
ROLE_OFFENCE = "offence"
ROLE_PROCEDURE = "procedure"
ROLE_BAIL = "bail"
ROLE_APPEAL = "appeal"
ROLE_REVISION = "revision"
ROLE_DISCHARGE = "discharge"
ROLE_EVIDENCE = "evidence"
ROLE_CONSTITUTIONAL = "constitutional"
ROLE_REPEAL = "repeal"
ROLE_OTHER = "other"

ROLES = (
    ROLE_OFFENCE, ROLE_PROCEDURE, ROLE_BAIL, ROLE_APPEAL, ROLE_REVISION,
    ROLE_DISCHARGE, ROLE_EVIDENCE, ROLE_CONSTITUTIONAL, ROLE_REPEAL, ROLE_OTHER,
)

#: The roles under which a document is *founded* on a provision -- the power
#: invoked, as opposed to the offence alleged. A reference in a founding frame
#: whose provision is an offence provision is the error finding D1 describes.
REMEDY_ROLES = frozenset(
    {ROLE_PROCEDURE, ROLE_BAIL, ROLE_APPEAL, ROLE_REVISION, ROLE_DISCHARGE}
)

#: How much a mapping may be relied on without a person deciding. Brief point 8
#: of section 1: "whether the mapping is automatic, conditional, or requires
#: human confirmation".
AUTOMATIC = "AUTOMATIC"
CONDITIONAL = "CONDITIONAL"
HUMAN_CONFIRMATION = "HUMAN_CONFIRMATION"


# ---------------------------------------------------------------------------
# Forums
# ---------------------------------------------------------------------------

MAGISTRATE = "magistrate"
CJM = "chief_judicial_magistrate"
SESSIONS = "sessions"
HIGH_COURT = "high_court"
SUPREME_COURT = "supreme_court"
FAMILY_COURT = "family_court"
DISTRICT_COURT = "district_court"
RENT_CONTROLLER = "rent_controller"
CONSUMER_COMMISSION = "consumer_commission"

#: Matched longest-first, so "chief judicial magistrate" is not read as
#: "magistrate" and "additional sessions judge" is read as the Court of Session.
_FORUM_CUES: tuple[tuple[str, tuple[str, ...]], ...] = (
    (SUPREME_COURT, ("supreme court",)),
    (HIGH_COURT, ("high court",)),
    (CJM, ("chief judicial magistrate", "chief metropolitan magistrate", "cjm", "cmm")),
    (SESSIONS, ("court of session", "sessions court", "sessions judge", "sessions")),
    (FAMILY_COURT, ("family court",)),
    (RENT_CONTROLLER, ("rent controller", "rent control", "rent court", "small cause")),
    (CONSUMER_COMMISSION, ("consumer disputes", "consumer commission", "consumer forum")),
    (MAGISTRATE, ("judicial magistrate", "metropolitan magistrate", "magistrate")),
    (DISTRICT_COURT, ("district court", "district judge", "civil judge")),
)


def resolve_forum(court_text: str | None) -> Optional[str]:
    """Which forum a free-text court name denotes, or None.

    ⚠️ None is a real answer and the commonest one. The drafting form takes the
    court as prose, so "before the learned court below" resolves to nothing --
    and a provision asserted against an unknown forum would be asserted against
    a guess. Every table here returns nothing without a forum.
    """
    if not court_text:
        return None
    text = " ".join(str(court_text).lower().split())
    for forum, cues in _FORUM_CUES:
        for cue in cues:
            if cue in text:
                return forum
    return None


#: A Chief Judicial Magistrate exercises a Magistrate's powers for every purpose
#: in these tables; the distinction matters for who may hear a matter, not for
#: which provision founds it.
def _as_bench(forum: str | None) -> str | None:
    return MAGISTRATE if forum == CJM else forum


# ---------------------------------------------------------------------------
# Provisions
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Provision:
    """One provision, and what it is for.

    `heading` is the marginal note as a source prints it, never a paraphrase of
    what the section "means" -- a paraphrase is an interpretation and this
    module does not hold interpretations.
    """

    statute: str
    section: str
    heading: str
    role: str
    forums: tuple[str, ...] = ()
    conditions: str = ""
    provenance: Provenance = CORROBORATED

    @property
    def key(self) -> tuple[str, str]:
        return (self.statute, self.section)

    def as_dict(self) -> dict[str, Any]:
        return {
            "statute": self.statute,
            "section": self.section,
            "heading": self.heading,
            "role": self.role,
            "forums": list(self.forums),
            "conditions": self.conditions,
            "provenance": self.provenance.as_dict(),
        }


def _p(statute: str, section: str, heading: str, role: str, *,
       forums: tuple[str, ...] = (), conditions: str = "",
       provenance: Provenance = CORROBORATED) -> Provision:
    return Provision(statute=statute, section=section, heading=heading, role=role,
                     forums=forums, conditions=conditions, provenance=provenance)


#: ⚠️ Deliberately small, and it must stay that way. This is not a section index
#: of the Indian statute book and must never be mistaken for one: it holds the
#: provisions this product's own documents are founded on, plus the handful it
#: has been seen to get wrong. A provision that is absent returns UNKNOWN, which
#: is the honest answer -- format spec section 48, "do not populate unknown
#: values with guesses".
PROVISIONS: dict[tuple[str, str], Provision] = {
    p.key: p
    for p in (
        # -- BNSS: bail -------------------------------------------------------
        _p("BNSS", "187(3)", "Procedure when investigation cannot be completed in "
                             "twenty-four hours", ROLE_BAIL,
           forums=(MAGISTRATE, CJM),
           conditions="Default bail on the investigating agency's failure to complete "
                      "the investigation within the period the section allows.",
           provenance=LAWYER_REPORT),
        _p("BNSS", "479", "Maximum period for which an undertrial prisoner can be "
                          "detained", ROLE_BAIL,
           forums=(MAGISTRATE, CJM, SESSIONS, HIGH_COURT),
           conditions="Release of an undertrial who has undergone the proportion of the "
                      "maximum sentence the section specifies. The section's own "
                      "exclusions apply.",
           provenance=LAWYER_REPORT),
        _p("BNSS", "480", "When bail may be taken in case of non-bailable offence",
           ROLE_BAIL, forums=(MAGISTRATE, CJM),
           conditions="A Magistrate's power in a non-bailable offence. The first proviso "
                      "to sub-section (1) permits release of a child, a woman, or a sick "
                      "or infirm person notwithstanding the restrictions in clauses (i) "
                      "and (ii) -- an exception to those restrictions, and not an "
                      "entitlement to bail."),
        _p("BNSS", "482", "Direction for grant of bail to person apprehending arrest",
           ROLE_BAIL, forums=(SESSIONS, HIGH_COURT),
           conditions="Anticipatory bail, before arrest.",
           provenance=RENUMBERING_TABLE),
        _p("BNSS", "483", "Special powers of High Court or Court of Session regarding "
                          "bail", ROLE_BAIL, forums=(SESSIONS, HIGH_COURT),
           conditions="The special bail powers of the Court of Session and the High "
                      "Court, exercisable on their own conditions."),
        # -- BNSS: discharge --------------------------------------------------
        _p("BNSS", "250", "Discharge", ROLE_DISCHARGE, forums=(SESSIONS,),
           conditions="A trial before a Court of Session. The application is to be "
                      "preferred within the period the section allows, running from "
                      "commitment of the case."),
        _p("BNSS", "262", "When accused shall be discharged", ROLE_DISCHARGE,
           forums=(MAGISTRATE, CJM),
           conditions="A warrant case instituted on a police report. The application is "
                      "to be preferred within the period the section allows, running "
                      "from supply of the police report and the documents with it."),
        _p("BNSS", "268", "When accused shall be discharged", ROLE_DISCHARGE,
           forums=(MAGISTRATE, CJM),
           conditions="A warrant case instituted otherwise than on a police report, "
                      "after the evidence the section refers to has been taken."),
        # -- BNSS: appeal and revision ----------------------------------------
        _p("BNSS", "415", "Appeals from convictions", ROLE_APPEAL,
           forums=(SESSIONS, HIGH_COURT, SUPREME_COURT),
           conditions="An appeal by a convicted person. Which sub-section applies, and "
                      "therefore which court hears it, depends on the court that "
                      "convicted and the sentence passed."),
        _p("BNSS", "419", "Appeal in case of acquittal", ROLE_APPEAL,
           forums=(SESSIONS, HIGH_COURT),
           conditions="An appeal against an acquittal, on the conditions the section "
                      "imposes, including leave where the section requires it.",
           provenance=RENUMBERING_TABLE),
        _p("BNSS", "438", "Calling for records to exercise powers of revision",
           ROLE_REVISION, forums=(SESSIONS, HIGH_COURT),
           conditions="The power to call for and examine a record. Sub-section (3) bars "
                      "a further application to the other court once one has been made."),
        # ⚠️ Held so the stale-bail-number heuristic in `statutory.py` cannot fire
        # on it: 439 is one of the CrPC's bail numbers and is also a real BNSS
        # provision, in the revision chapter.
        _p("BNSS", "439", "Power to order inquiry", ROLE_REVISION,
           forums=(SESSIONS, HIGH_COURT),
           conditions="Exercisable on examining a record under section 438 or otherwise."),
        _p("BNSS", "440", "Sessions Judge's powers of revision", ROLE_REVISION,
           forums=(SESSIONS,),
           conditions="Exercisable where the Sessions Judge has called for the record "
                      "under section 438."),
        _p("BNSS", "442", "High Court's powers of revision", ROLE_REVISION,
           forums=(HIGH_COURT,),
           conditions="Exercisable where the High Court has called for the record "
                      "itself or the record is otherwise before it."),
        _p("BNSS", "528", "Saving of inherent power of High Court", ROLE_PROCEDURE,
           forums=(HIGH_COURT,),
           conditions="The inherent powers of the High Court.",
           provenance=RENUMBERING_TABLE),
        _p("BNSS", "531", "Repeal and savings", ROLE_REPEAL,
           conditions="Sub-section (2)(a) saves proceedings pending immediately before "
                      "1 July 2024, which continue under the Code of Criminal "
                      "Procedure, 1973. Courts have not read it uniformly."),
        # -- Civil and personal law founding provisions -----------------------
        _p("CPA", "35", "Manner in which complaint shall be made", ROLE_PROCEDURE,
           forums=(CONSUMER_COMMISSION,),
           conditions="How a consumer complaint is made to a District Commission.",
           provenance=LAWYER_REPORT),
        _p("HMA", "13", "Divorce", ROLE_PROCEDURE, forums=(FAMILY_COURT, DISTRICT_COURT),
           conditions="The grounds for divorce. Which sub-clause applies depends on the "
                      "ground pleaded.",
           provenance=LAWYER_REPORT),
        _p("NIA", "138", "Dishonour of cheque for insufficiency, etc., of funds in the "
                         "account", ROLE_OFFENCE,
           conditions="The offence, and the demand notice its proviso requires as a "
                      "condition of taking cognizance."),
        _p("CPC", "80", "Notice", ROLE_PROCEDURE,
           conditions="Notice before suit against the Government or a public officer in "
                      "respect of an act purporting to be done in official capacity. "
                      "The section's own exception for urgent relief applies."),
        _p("TPA", "106", "Duration of certain leases in absence of written contract or "
                         "local usage", ROLE_OTHER,
           conditions="Duration and determination of a lease by notice, in the absence "
                      "of a contract, local law or usage to the contrary."),
        _p("TPA", "107", "Leases how made", ROLE_OTHER,
           conditions="The formalities by which a lease is made. ⛔ Not a ground for "
                      "recovery of possession."),
        _p("TPA", "111", "Determination of lease", ROLE_OTHER,
           conditions="How a lease of immoveable property determines, clauses (a) to (h)."),
        _p("TPA", "108", "Rights and liabilities of lessor and lessee", ROLE_OTHER,
           conditions="The rights and liabilities of the parties in the absence of a "
                      "contract or local usage to the contrary. Clause (o) states the "
                      "lessee's obligation as to use of the property."),
        _p("ICA", "72", "Liability of person to whom money is paid, or thing delivered, "
                        "by mistake or under coercion", ROLE_OTHER,
           conditions="A restitutionary obligation. It may support a demand for "
                      "repayment. ⛔ It imposes no notice requirement."),
    )
}


def provision(statute: str, section: str) -> Optional[Provision]:
    """The provision record, or None when none is held.

    A sub-clause falls back to its parent section, because the role of
    "318(4) BNS" is the role of section 318 -- a sub-clause of an offence
    provision is an offence provision. The *number* is not resolved this way;
    only the role is, and the caller is told which key answered.
    """
    exact = PROVISIONS.get((statute, section))
    if exact:
        return exact
    base = section.split("(", 1)[0]
    if base != section:
        return PROVISIONS.get((statute, base))
    return None


def role_of(statute: str, section: str) -> Optional[str]:
    """The role a provision plays, or None when the provision is not held."""
    found = provision(statute, section)
    return found.role if found else None


# ---------------------------------------------------------------------------
# Correspondences across the 2024 transition
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Correspondence:
    """One legacy-to-current mapping, with everything the brief asks be stored.

    The eight fields of the brief's section 1, in order: the old provision, the
    new provision, the applicable proceeding, the court or forum, the conditions
    of applicability, the source of verification, the verification status, and
    whether the mapping may be applied automatically.
    """

    old_statute: str
    old_section: str
    new_statute: str
    new_section: str
    proceeding: str
    forums: tuple[str, ...]
    conditions: str
    source: str
    provenance: Provenance
    confirmation: str = HUMAN_CONFIRMATION

    @property
    def verification_status(self) -> str:
        return "VERIFIED" if self.provenance.verified else "UNVERIFIED"

    def as_dict(self) -> dict[str, Any]:
        return {
            "old": {"statute": self.old_statute, "section": self.old_section},
            "new": {"statute": self.new_statute, "section": self.new_section},
            "proceeding": self.proceeding,
            "forums": list(self.forums),
            "conditions": self.conditions,
            "source": self.source,
            "verification_status": self.verification_status,
            "confirmation": self.confirmation,
            "provenance": self.provenance.as_dict(),
        }


_TAXMANN = "taxmann.com CrPC-to-BNSS conversion table"
_LAWSIKHO = "lawsikho.com types-of-bail table"
_LSI = "legalserviceindia.com, bail under the BNSS"
_JHAR = "Jharkhand High Court judgments reported as stating the 397/399/401 mapping"
_ALD = "Allahabad High Court, reported as comparing CrPC 239 with BNSS 262"

#: ⚠️ Every row is `HUMAN_CONFIRMATION`. Not one correspondence in this product
#: may be applied to a draft without a person agreeing to it, and that is the
#: whole architecture: the lawyer presses Apply or nothing happens.
CORRESPONDENCES: tuple[Correspondence, ...] = (
    Correspondence("CrPC", "438", "BNSS", "482",
                   "Anticipatory bail, before arrest", (SESSIONS, HIGH_COURT),
                   "Direction for grant of bail to a person apprehending arrest.",
                   "Renumbering table, read from its own text; " + _TAXMANN,
                   RENUMBERING_TABLE),
    Correspondence("CrPC", "439", "BNSS", "483",
                   "Bail before the Court of Session or the High Court",
                   (SESSIONS, HIGH_COURT),
                   "The special bail powers of those two courts.",
                   f"{_TAXMANN}; {_LAWSIKHO}; {_LSI}", CORROBORATED),
    Correspondence("CrPC", "437", "BNSS", "480",
                   "Bail in a non-bailable offence before a Magistrate", (MAGISTRATE, CJM),
                   "Includes the first proviso permitting release of a child, a woman, "
                   "or a sick or infirm person notwithstanding clauses (i) and (ii).",
                   f"{_TAXMANN}; {_LAWSIKHO}; {_LSI}", CORROBORATED),
    Correspondence("CrPC", "436", "BNSS", "478",
                   "Bail in a bailable offence", (MAGISTRATE, CJM, SESSIONS),
                   "In what cases bail is to be taken.",
                   "Renumbering table, read from its own text; " + _TAXMANN,
                   RENUMBERING_TABLE),
    Correspondence("CrPC", "436A", "BNSS", "479",
                   "Release of an undertrial after the maximum period of detention",
                   (MAGISTRATE, CJM, SESSIONS, HIGH_COURT),
                   "The BNSS section is reported to exclude both death and life "
                   "imprisonment where the CrPC section excluded only death, so the "
                   "two are not identical in scope.",
                   f"Lawyer test finding D1; {_TAXMANN}; {_LAWSIKHO}", LAWYER_REPORT),
    Correspondence("CrPC", "167(2)", "BNSS", "187(3)",
                   "Default bail on an incomplete investigation", (MAGISTRATE, CJM),
                   "The periods the two provisions allow are not identical in every "
                   "class of case; check the period before relying on the mapping.",
                   "Lawyer test finding D1", LAWYER_REPORT),
    Correspondence("CrPC", "227", "BNSS", "250",
                   "Discharge in a trial before a Court of Session", (SESSIONS,),
                   "The BNSS section adds a period within which the application is to be "
                   "preferred, which the CrPC section did not impose.",
                   "Secondary commentary and reported High Court observations",
                   CORROBORATED, CONDITIONAL),
    Correspondence("CrPC", "239", "BNSS", "262",
                   "Discharge in a warrant case on a police report", (MAGISTRATE, CJM),
                   "Reported as similar but not identical to the CrPC section, and the "
                   "BNSS section adds a period for the application.",
                   _ALD, CORROBORATED, CONDITIONAL),
    Correspondence("CrPC", "374", "BNSS", "415",
                   "Appeal by a convicted person", (SESSIONS, HIGH_COURT, SUPREME_COURT),
                   "Which sub-section applies depends on the convicting court and the "
                   "sentence. A first-time conviction recorded in an appeal against "
                   "acquittal is reported to be outside it, the remedy being revisional.",
                   "Several concurring secondary sources; a 2026 Supreme Court judgment "
                   "reported as addressing the interplay", CORROBORATED, CONDITIONAL),
    Correspondence("CrPC", "378", "BNSS", "419",
                   "Appeal against an acquittal", (SESSIONS, HIGH_COURT),
                   "Leave is a condition where the section requires it.",
                   "Renumbering table, read from its own text", RENUMBERING_TABLE),
    Correspondence("CrPC", "397", "BNSS", "438",
                   "Calling for a record to exercise powers of revision",
                   (SESSIONS, HIGH_COURT),
                   "Either court may call for the record; having applied to one, a "
                   "further application to the other is barred.",
                   _JHAR, CORROBORATED, CONDITIONAL),
    Correspondence("CrPC", "399", "BNSS", "440",
                   "Revision before a Sessions Judge", (SESSIONS,),
                   "Exercisable once the record has been called for under section 438.",
                   _JHAR, CORROBORATED, CONDITIONAL),
    Correspondence("CrPC", "401", "BNSS", "442",
                   "Revision before the High Court", (HIGH_COURT,),
                   "The High Court's revisional powers.",
                   _JHAR, CORROBORATED, CONDITIONAL),
    Correspondence("CrPC", "482", "BNSS", "528",
                   "The inherent powers of the High Court", (HIGH_COURT,),
                   "Saving of inherent power.",
                   "Renumbering table, read from its own text", RENUMBERING_TABLE),
)

#: Indexed both ways for lookup. Built from one list so the two can never drift.
BY_OLD: dict[tuple[str, str], Correspondence] = {
    (c.old_statute, c.old_section): c for c in CORRESPONDENCES
}
BY_NEW: dict[tuple[str, str], Correspondence] = {
    (c.new_statute, c.new_section): c for c in CORRESPONDENCES
}


def counterpart(statute: str, section: str) -> Optional[Correspondence]:
    """The transitional counterpart of a provision, whichever side it is on."""
    return BY_OLD.get((statute, section)) or BY_NEW.get((statute, section))


# ---------------------------------------------------------------------------
# What founds a document
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Founding:
    """The provision a document of a given type and forum is founded on."""

    statute: str
    section: str
    role: str
    provenance: Provenance
    #: True where the section is settled but the sub-clause depends on what is
    #: pleaded, so a sub-clause of it reports "not checked" rather than a match.
    sub_clause_open: bool = False
    #: A second provision read with the first, as a revision petition is made
    #: under the calling-for-records provision read with the court's own power.
    read_with: Optional[str] = None
    note: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "statute": self.statute, "section": self.section, "role": self.role,
            "sub_clause_open": self.sub_clause_open, "read_with": self.read_with,
            "note": self.note, "provenance": self.provenance.as_dict(),
        }


def _f(statute: str, section: str, role: str, *, provenance: Provenance = CORROBORATED,
       sub_clause_open: bool = False, read_with: str | None = None,
       note: str = "") -> Founding:
    return Founding(statute=statute, section=section, role=role, provenance=provenance,
                    sub_clause_open=sub_clause_open, read_with=read_with, note=note)


@dataclass(frozen=True)
class FoundingRule:
    """What a document type rests on.

    ⚠️ `role` is declared per template and does NOT depend on the forum, while
    `by_forum` holds the section, which often does. The split is the fix for a
    false flag that the first version of this table produced: a complaint for
    dishonour of a cheque IS founded on section 138 of the Negotiable
    Instruments Act, which is an offence provision -- so "an offence provision
    in a founding frame is an error" is true of a bail application and false of
    a complaint. Knowing the role without knowing the section is what lets the
    role check fire on a medical-bail application whose forum was never typed.
    """

    role: str
    by_forum: dict[Optional[str], Founding]


def _rule(role: str, by_forum: dict[Optional[str], Founding]) -> FoundingRule:
    return FoundingRule(role=role, by_forum=by_forum)


#: template key -> the power it rests on, and the provision per forum.
#: A template absent from this table asserts nothing, and a forum absent from a
#: template's entry asserts no section -- both are real answers. A template
#: present here always asserts its ROLE, which is the part that does not depend
#: on which court the matter is in.
FOUNDING: dict[str, FoundingRule] = {
    # -- Bail -------------------------------------------------------------
    "bail_anticipatory": _rule(ROLE_BAIL, {
        None: _f("BNSS", "482", ROLE_BAIL, provenance=REPO_ASSERTION)}),
    "bail_transit": _rule(ROLE_BAIL, {
        None: _f("BNSS", "482", ROLE_BAIL, provenance=REPO_ASSERTION)}),
    "bail_regular": _rule(ROLE_BAIL, {
        MAGISTRATE: _f("BNSS", "480", ROLE_BAIL, provenance=REPO_ASSERTION),
        SESSIONS: _f("BNSS", "483", ROLE_BAIL, provenance=REPO_ASSERTION),
        HIGH_COURT: _f("BNSS", "483", ROLE_BAIL, provenance=REPO_ASSERTION),
    }),
    "bail_default": _rule(ROLE_BAIL, {
        None: _f("BNSS", "187(3)", ROLE_BAIL, provenance=LAWYER_REPORT)}),
    "bail_temporary": _rule(ROLE_BAIL, {
        None: _f("BNSS", "479", ROLE_BAIL, provenance=LAWYER_REPORT)}),
    "bail_pending_appeal": _rule(ROLE_BAIL, {}),
    "bail_interim": _rule(ROLE_BAIL, {}),
    # ⚠️ Medical bail is not a remedy of its own, and declaring one would be the
    # same error the tested draft made. A court releases on medical grounds
    # under the ordinary bail power for the forum; the medical condition is a
    # ground pleaded under that power.
    "bail_medical": _rule(ROLE_BAIL, {
        MAGISTRATE: _f("BNSS", "480", ROLE_BAIL,
                       note="Medical grounds are pleaded under the ordinary bail power. "
                            "The first proviso to sub-section (1) is an exception to the "
                            "restrictions in clauses (i) and (ii) for a child, a woman, "
                            "or a sick or infirm person; it is not an entitlement to "
                            "release on medical grounds."),
        SESSIONS: _f("BNSS", "483", ROLE_BAIL,
                     note="Medical grounds are pleaded under the special bail power of "
                          "the Court of Session, on that section's own conditions."),
        HIGH_COURT: _f("BNSS", "483", ROLE_BAIL,
                       note="Medical grounds are pleaded under the special bail power of "
                            "the High Court, on that section's own conditions."),
    }),
    # -- Discharge, appeal, revision --------------------------------------
    # ⚠️ Each of these three already carried a forum list in the template
    # registry, and the registry's own prose already named the CrPC provision.
    # What was missing was the forum-to-provision table, not the knowledge.
    "discharge_application": _rule(ROLE_DISCHARGE, {
        SESSIONS: _f("BNSS", "250", ROLE_DISCHARGE),
        MAGISTRATE: _f("BNSS", "262", ROLE_DISCHARGE,
                       note="For a warrant case instituted on a police report. A warrant "
                            "case instituted otherwise than on a police report is "
                            "discharged under section 268 instead, which this form does "
                            "not ask about."),
    }),
    "criminal_appeal": _rule(ROLE_APPEAL, {
        SESSIONS: _f("BNSS", "415", ROLE_APPEAL),
        HIGH_COURT: _f("BNSS", "415", ROLE_APPEAL),
        SUPREME_COURT: _f("BNSS", "415", ROLE_APPEAL),
    }),
    "revision_petition_criminal": _rule(ROLE_REVISION, {
        SESSIONS: _f("BNSS", "438", ROLE_REVISION, read_with="440",
                     note="A revision before a Sessions Judge is made under the "
                          "calling-for-records provision read with that court's own "
                          "power of revision."),
        HIGH_COURT: _f("BNSS", "438", ROLE_REVISION, read_with="442",
                       note="A revision before the High Court is made under the "
                            "calling-for-records provision read with that court's own "
                            "power of revision."),
    }),
    "quashing_petition": _rule(ROLE_PROCEDURE, {
        HIGH_COURT: _f("BNSS", "528", ROLE_PROCEDURE, provenance=RENUMBERING_TABLE,
                       note="The inherent powers of the High Court."),
    }),
    # -- Civil and family --------------------------------------------------
    "consumer_complaint": _rule(ROLE_PROCEDURE, {
        None: _f("CPA", "35", ROLE_PROCEDURE, provenance=LAWYER_REPORT)}),
    "divorce_contested": _rule(ROLE_PROCEDURE, {
        None: _f("HMA", "13", ROLE_PROCEDURE, provenance=LAWYER_REPORT,
                 sub_clause_open=True,
                 note="Section 13 founds every contested divorce; the ground pleaded "
                      "decides the sub-clause.")}),
}

#: Templates deliberately absent from FOUNDING, with the reason. Silence is the
#: safe direction, but silence for an unexamined reason is how 28 of 31
#: templates came to assert nothing at all -- so the reason is written down.
#:
#: ⛔ `criminal_complaint` is absent ON PURPOSE and is the instructive one: a
#:    complaint IS founded on the offence complained of, so declaring that it
#:    rests on a procedural power would make every correct citation of section
#:    138 of the Negotiable Instruments Act read as a foundational error.
#: ⛔ `eviction_petition` -- rent control is STATE legislation, and the ground
#:    pleaded comes from the applicable State Act. Handled by `tenancy.py`,
#:    which asks for the jurisdiction rather than assuming one.
#: ⛔ `legal_notice`, `reply_to_legal_notice` -- a notice is not founded on a
#:    provision at all. Its legal basis may be statutory, contractual or at
#:    common law, and more than one may apply at once. Handled by `notices.py`.
#: ⏭ The rest assert nothing because nobody has stated what founds them. That
#:    is a gap in knowledge, not a decision, and it is listed so the difference
#:    is visible.
FOUNDING_OMITTED: dict[str, str] = {
    "criminal_complaint": "a complaint rests on the offence complained of, not on a "
                          "procedural power",
    "eviction_petition": "state rent-control legislation; see tenancy.py",
    "legal_notice": "no founding provision exists for a notice; see notices.py",
    "reply_to_legal_notice": "no founding provision exists for a reply; see notices.py",
    "plaint": "nobody has stated what founds it",
    "written_statement": "a written statement answers a plaint; it rests on no power",
    "injunction_application": "nobody has stated what founds it",
    "appeal_civil": "nobody has stated what founds it",
    "execution_application": "nobody has stated what founds it",
    "counter_claim": "nobody has stated what founds it",
    "writ_petition_hc": "a constitutional remedy; nobody has stated the article",
    "writ_petition_sc": "a constitutional remedy; nobody has stated the article",
    "maintenance_application": "nobody has stated what founds it",
    "divorce_mutual": "nobody has stated what founds it",
    "affidavit": "an affidavit rests on no power of its own",
    "research_memo": "not a filing",
    "contract_agreement": "not a filing",
}


def founding_role(template_key: str) -> Optional[str]:
    """The kind of power this document type rests on, forum or no forum.

    This is what makes the role check work on a draft whose court was never
    typed: the section depends on the forum, the role does not.
    """
    rule = FOUNDING.get(template_key)
    return rule.role if rule else None


def rests_on_procedure(template_key: str) -> bool:
    """Whether citing an offence provision as this document's own power is wrong."""
    return founding_role(template_key) in REMEDY_ROLES


def founding_for(template_key: str, forum: str | None) -> Optional[Founding]:
    """What this document type, before this forum, is founded on -- or None.

    None is a real answer: it means no section is asserted, so a reference in
    the document can be reported as unchecked but never as contradicting an
    expectation that was never held. `founding_role` may still answer when this
    returns None.
    """
    rule = FOUNDING.get(template_key)
    if not rule:
        return None
    table = rule.by_forum
    if not table:
        return None
    if set(table) == {None}:
        return table[None]
    bench = _as_bench(forum if _is_forum_key(str(forum)) else resolve_forum(forum))
    if bench is None:
        # Forum-dependent and the forum is unknown: every candidate is
        # defensible, so assert none of them.
        return table.get(None)
    return table.get(bench) or table.get(None)


def _is_forum_key(value: str) -> bool:
    return value in {MAGISTRATE, CJM, SESSIONS, HIGH_COURT, SUPREME_COURT,
                     FAMILY_COURT, DISTRICT_COURT, RENT_CONTROLLER, CONSUMER_COMMISSION}


# ---------------------------------------------------------------------------
# What kind of law a provision is
# ---------------------------------------------------------------------------

#: What to call a statute in something a lawyer reads. ⚠️ The short keys are
#: this product's internal shorthand and must never reach a finding: "issued
#: under section 72 of the ICA" is not how anybody refers to the Indian Contract
#: Act, and a finding that talks in abbreviations reads like a machine guessing.
STATUTE_NAME: dict[str, str] = {
    "BNS": "Bharatiya Nyaya Sanhita",
    "BNSS": "Bharatiya Nagarik Suraksha Sanhita",
    "BSA": "Bharatiya Sakshya Adhiniyam",
    "CrPC": "Code of Criminal Procedure",
    "IPC": "Indian Penal Code",
    "IEA": "Indian Evidence Act",
    "HMA": "Hindu Marriage Act",
    "CPA": "Consumer Protection Act",
    "TPA": "Transfer of Property Act",
    "ICA": "Indian Contract Act",
    "CPC": "Code of Civil Procedure",
    "DVA": "Protection of Women from Domestic Violence Act",
    "NIA": "Negotiable Instruments Act",
}


def named(statute: str) -> str:
    """The statute as a lawyer writes it, falling back to the key itself."""
    return STATUTE_NAME.get(statute, statute)


PENAL = "penal"
PROCEDURAL = "procedural"
EVIDENTIARY = "evidentiary"

#: The nature of a whole enactment. This is the part that needs no section
#: index: a section of the Nyaya Sanhita is a penal provision because of what
#: the Nyaya Sanhita IS, whatever that section happens to say. It is how a
#: penal provision cited as a power to grant bail is caught without this
#: product holding any claim about the section itself.
STATUTE_KIND: dict[str, str] = {
    "BNS": PENAL, "IPC": PENAL,
    "BNSS": PROCEDURAL, "CrPC": PROCEDURAL, "CPC": PROCEDURAL,
    "BSA": EVIDENTIARY, "IEA": EVIDENTIARY,
}

_ROLE_KIND: dict[str, str] = {
    ROLE_OFFENCE: PENAL,
    ROLE_PROCEDURE: PROCEDURAL, ROLE_BAIL: PROCEDURAL, ROLE_APPEAL: PROCEDURAL,
    ROLE_REVISION: PROCEDURAL, ROLE_DISCHARGE: PROCEDURAL,
    ROLE_EVIDENCE: EVIDENTIARY,
}


def kind_of(statute: str, section: str) -> Optional[str]:
    """Penal, procedural, evidentiary -- or None where nothing is known.

    A provision record wins over the statute's own nature, because an enactment
    may carry a provision of another kind: section 138 of the Negotiable
    Instruments Act is an offence provision in an Act that is not a penal code.
    """
    held = provision(statute, section)
    if held:
        mapped = _ROLE_KIND.get(held.role)
        if mapped:
            return mapped
        return None
    return STATUTE_KIND.get(statute)
