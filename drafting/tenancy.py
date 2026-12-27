"""
Which law governs an eviction, and whether this petition pleads under it.

⛔ **Rent control is State legislation, and that single fact is the whole of
this module.** The tested draft pleaded section 107 of the Transfer of Property
Act -- which is about how a lease is made, not about recovering possession --
and nothing flagged it, because `eviction_petition` declared no governing
provision. The reason it declared none was sound: the draft should have pleaded
section 14(1)(e) of the Delhi Rent Control Act, but a Mumbai eviction is under
Maharashtra's Act and a Bangalore one under Karnataka's, so declaring Delhi's
Act for every eviction in India would have replaced a wrong citation with a
confidently wrong one.

What was missing was not a provision. It was the question: **where is the
property?** This module asks it, and asserts nothing until it is answered.

Two things it is careful not to do:

* ⚠️ **A State this table does not cover is not a State without rent control.**
  An unmapped jurisdiction returns "not held", never "no such law".
* ⚠️ **A Transfer of Property Act citation in an eviction petition is not
  automatically wrong.** Section 106 determines a tenancy by notice and section
  111 determines a lease, and a rent-control statute may build on either -- one
  State's Act expressly refers to the lessee's obligation in section 108(o).
  Only section 107, the formalities by which a lease is made, is flagged, and
  only as what it is: not a ground of eviction.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional

from Backend.drafting import provisions as prov

# ---------------------------------------------------------------------------
# Provenance
# ---------------------------------------------------------------------------

#: Stated in the implementation brief of 27 Dec 2026, which names the Acts and
#: the provisions and says in terms that they are illustrative and are to be
#: verified. Recorded as a practitioner's statement for that reason: better than
#: this codebase held, and not the bare Act.
BRIEF_STATEMENT = prov.Provenance(
    source_type=prov.PRACTITIONER_STATEMENT,
    detail=(
        "Named in the CaseSpace eviction and rent-control brief of 27 Dec 2026, which "
        "states these mappings as illustrative and to be verified against the State "
        "Act before use. Not a reading of the bare Act."
    ),
)

_DELHI_SOURCE = prov.Provenance(
    source_type=prov.SECONDARY_CORROBORATED,
    detail=(
        "Reported Delhi High Court eviction petitions and secondary commentary "
        "describe section 14(1)(e) of the Delhi Rent Control Act, 1958 as the bona "
        "fide requirement ground. The bare Act was not read."
    ),
)


# ---------------------------------------------------------------------------
# The regime a landlord-tenant matter sits in
# ---------------------------------------------------------------------------

RENT_CONTROL = "rent_control"
TRANSFER_OF_PROPERTY = "transfer_of_property"
CONTRACTUAL_TERMINATION = "contractual_termination"
SPECIAL_LEGISLATION = "special_legislation"
OTHER_POSSESSION = "other_possession"

EVICTION_REGIMES: dict[str, str] = {
    RENT_CONTROL: "Eviction under the applicable rent-control legislation",
    TRANSFER_OF_PROPERTY: "Determination of tenancy under transfer-of-property principles",
    CONTRACTUAL_TERMINATION: "Termination under the agreement between the parties",
    SPECIAL_LEGISLATION: "Recovery of possession under special legislation",
    OTHER_POSSESSION: "Another recognised recovery-of-possession proceeding",
}

RESIDENTIAL = "residential"
COMMERCIAL = "commercial"
INDUSTRIAL = "industrial"
OTHER_PREMISES = "other"

PROPERTY_CLASSES: dict[str, str] = {
    RESIDENTIAL: "Residential", COMMERCIAL: "Commercial",
    INDUSTRIAL: "Industrial", OTHER_PREMISES: "Other",
}

# Grounds, as classifications rather than as any one State's wording.
BONA_FIDE_REQUIREMENT = "bona_fide_requirement"
NON_PAYMENT = "non_payment_of_rent"
SUBLETTING = "unauthorised_subletting"
CHANGE_OF_USE = "change_of_use"
STRUCTURAL_ALTERATION = "unauthorised_alteration"
TENANCY_DETERMINED = "tenancy_determined"
DEMOLITION = "demolition_or_reconstruction"
OTHER_GROUND = "other"

EVICTION_GROUNDS: dict[str, str] = {
    BONA_FIDE_REQUIREMENT: "Bona fide requirement of the landlord",
    NON_PAYMENT: "Non-payment of rent",
    SUBLETTING: "Unauthorised subletting or assignment",
    CHANGE_OF_USE: "Change of use or misuse of the premises",
    STRUCTURAL_ALTERATION: "Unauthorised structural alteration",
    TENANCY_DETERMINED: "Expiry or determination of the tenancy",
    DEMOLITION: "Demolition or reconstruction",
    OTHER_GROUND: "Another ground available under the applicable Act",
}


# ---------------------------------------------------------------------------
# Jurisdictions
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class RentRegime:
    """The rent-control law of one jurisdiction, with what it is held to say.

    Every field the brief's section 13C asks be stored. `grounds` maps a ground
    classification to the provision of THAT Act -- never to another State's,
    which is the transplant this module exists to prevent.
    """

    state: str
    label: str
    statute: str
    citation: str
    territorial: str
    classes: tuple[str, ...]
    exemptions: str
    grounds: dict[str, str]
    forum: str
    procedure: str
    provenance: prov.Provenance

    def as_dict(self) -> dict[str, Any]:
        return {
            "state": self.state, "label": self.label, "statute": self.statute,
            "citation": self.citation, "territorial": self.territorial,
            "classes": list(self.classes), "exemptions": self.exemptions,
            "grounds": dict(self.grounds), "forum": self.forum,
            "procedure": self.procedure, "verification_status": (
                "VERIFIED" if self.provenance.verified else "UNVERIFIED"),
            "provenance": self.provenance.as_dict(),
        }


#: ⚠️ Two States, and the number is the point. India has a rent-control Act for
#: almost every State and Union Territory; this table holds the two that have
#: been stated to this product, so that the other thirty-odd return "not held"
#: rather than Delhi's Act. Add a jurisdiction by stating its Act, its grounds
#: and its forum -- never by assuming another State's wording carries over.
RENT_REGIMES: dict[str, RentRegime] = {
    "DL": RentRegime(
        state="DL", label="Delhi",
        statute="Delhi Rent Control Act, 1958",
        citation="DRCA",
        territorial="The areas of Delhi to which the Act extends.",
        classes=(RESIDENTIAL, COMMERCIAL),
        exemptions="The Act's own exemptions apply, including by reference to rent "
                   "and to the class of premises. Whether the Act covers these "
                   "premises at all is the first question, not the ground.",
        grounds={
            BONA_FIDE_REQUIREMENT: "14(1)(e)",
        },
        forum="Rent Controller",
        procedure="A petition on the bona fide requirement ground is commonly run "
                  "through the Act's summary procedure, which has its own conditions.",
        provenance=_DELHI_SOURCE,
    ),
    "MH": RentRegime(
        state="MH", label="Maharashtra",
        statute="Maharashtra Rent Control Act, 1999",
        citation="MRCA",
        territorial="The areas of Maharashtra to which the Act extends.",
        classes=(RESIDENTIAL, COMMERCIAL),
        exemptions="The Act's own exemptions apply. Whether the Act covers these "
                   "premises is the first question.",
        grounds={
            BONA_FIDE_REQUIREMENT: "16(1)(g)",
        },
        forum="The court on which the Act confers jurisdiction",
        procedure="The bona fide requirement ground is stated to be subject to the "
                  "Act's own conditions, including the comparative hardship the Act "
                  "requires to be considered.",
        provenance=BRIEF_STATEMENT,
    ),
}

#: A State's Act may build on the general law rather than displace it. One such
#: reference is recorded because the brief names it, and because it is the
#: counter-example to "a Transfer of Property Act citation in an eviction
#: petition is wrong".
ACT_REFERENCES_GENERAL_LAW: dict[tuple[str, str], str] = {
    ("MH", "16(1)(a)"): "TPA 108(o)",
}


#: ⚠️ The drafting form ALREADY collects this, and that is the discovery that
#: made this module cheap to build: `DraftRequest.jurisdiction` is a key into
#: `templates_registry.JURISDICTION_RULES` and has been since before any of
#: this. Nothing ever passed it to a statutory check. So an eviction petition
#: knew which State it was in the whole time and the checker was never told.
JURISDICTION_TO_STATE: dict[str, str] = {
    "delhi": "DL", "maharashtra": "MH", "karnataka": "KA", "tamil_nadu": "TN",
    "uttar_pradesh": "UP", "west_bengal": "WB", "rajasthan": "RJ", "gujarat": "GJ",
    "madhya_pradesh": "MP", "andhra_pradesh": "AP", "telangana": "TS", "kerala": "KL",
    "punjab_haryana": "PB",
}

#: ⛔ Two keys that are not a State and must not be read as one. "Pan-India" is
#: a coherent answer for a central enactment and an incoherent one for rent
#: control, which no central Act governs; the Supreme Court is a forum, not a
#: territory. Both resolve to "no State recorded" rather than to a State.
NOT_A_STATE = frozenset({"pan_india", "supreme_court"})


#: The States and Union Territories by the name a lawyer types into the court
#: section's required "State" field, which is free text.
#:
#: ⚠️ This exists because the first version took the first two letters of
#: whatever arrived, so "Delhi" became "DE" and "Maharashtra" became "MA" --
#: neither a code this module holds, so a Delhi eviction reported that no
#: rent-control Act was on record for it while the Delhi Act sat in the table.
#: Wrong in the quiet direction: a correct petition told it could not be
#: checked. An unrecognised name now returns None rather than a guess.
STATE_NAMES: dict[str, str] = {
    "andhra pradesh": "AP", "arunachal pradesh": "AR", "assam": "AS", "bihar": "BR",
    "chhattisgarh": "CG", "goa": "GA", "gujarat": "GJ", "haryana": "HR",
    "himachal pradesh": "HP", "jharkhand": "JH", "karnataka": "KA", "kerala": "KL",
    "madhya pradesh": "MP", "maharashtra": "MH", "manipur": "MN", "meghalaya": "ML",
    "mizoram": "MZ", "nagaland": "NL", "odisha": "OD", "orissa": "OD",
    "punjab": "PB", "rajasthan": "RJ", "sikkim": "SK", "tamil nadu": "TN",
    "telangana": "TS", "tripura": "TR", "uttar pradesh": "UP", "uttarakhand": "UK",
    "west bengal": "WB",
    # Union Territories, including the three spellings of Delhi that reach a
    # cause title: "Delhi", "New Delhi" and "NCT of Delhi" are one territory.
    "delhi": "DL", "new delhi": "DL", "nct of delhi": "DL",
    "national capital territory of delhi": "DL",
    "andaman and nicobar islands": "AN", "chandigarh": "CH",
    "dadra and nagar haveli and daman and diu": "DH", "jammu and kashmir": "JK",
    "ladakh": "LA", "lakshadweep": "LD", "puducherry": "PY", "pondicherry": "PY",
}


def normalise_state(value: str | None) -> Optional[str]:
    """A State code from a two-letter code, a jurisdiction key, or a State's name.

    ⛔ Returns None for anything it does not recognise. A guess here is worse
    than an absence: an absence is reported to the lawyer as "the State was not
    recorded", and a guess silently answers a question about the wrong State.
    """
    if not value:
        return None
    text = " ".join(str(value).strip().lower().split())
    if not text or text in NOT_A_STATE:
        return None
    if text in JURISDICTION_TO_STATE:
        return JURISDICTION_TO_STATE[text]
    if text in STATE_NAMES:
        return STATE_NAMES[text]
    # A bare two-letter code, which is how this module stores them.
    upper = text.upper()
    return upper if len(upper) == 2 and upper.isalpha() else None


def regime_for(state: str | None) -> Optional[RentRegime]:
    """The rent-control law held for a State, or None.

    ⛔ None means NOT HELD. It does not mean the State has no rent-control law,
    and no caller may report it that way.
    """
    code = normalise_state(state)
    if not code:
        return None
    return RENT_REGIMES.get(code)


# ---------------------------------------------------------------------------
# Outcomes
# ---------------------------------------------------------------------------

VERIFIED_REGIME = "VERIFIED_REGIME"
VERIFIED_GROUND = "VERIFIED_GROUND"
VERIFIED_EXEMPT = "VERIFIED_EXEMPT"
#: A general-law provision that is in order in an eviction petition. Its own
#: state, so that "the Transfer of Property Act is cited and that is fine" and
#: "the rent-control Act applies" are two separate things the lawyer can read.
VERIFIED_GENERAL_LAW = "VERIFIED_GENERAL_LAW"
REGIME_POSSIBLE = "REGIME_POSSIBLE"
WRONG_TERRITORY = "WRONG_TERRITORY"
WRONG_PROVISION = "WRONG_PROVISION"
WRONG_GROUND = "WRONG_GROUND"
FORUM_UNRESOLVED = "FORUM_UNRESOLVED"
JURISDICTION_NOT_COLLECTED = "JURISDICTION_NOT_COLLECTED"
REGIME_NOT_HELD = "REGIME_NOT_HELD"
NEEDS_LEGAL_VERIFICATION = "NEEDS_LEGAL_VERIFICATION"

_NEEDS_REVIEW = frozenset({
    WRONG_TERRITORY, WRONG_PROVISION, WRONG_GROUND, FORUM_UNRESOLVED,
    JURISDICTION_NOT_COLLECTED, REGIME_NOT_HELD, NEEDS_LEGAL_VERIFICATION,
    REGIME_POSSIBLE,
})


@dataclass
class TenancyFinding:
    status: str
    reason: str
    original: str = ""
    suggested: Optional[str] = None
    provenance: Optional[dict[str, Any]] = None

    @property
    def needs_review(self) -> bool:
        return self.status in _NEEDS_REVIEW

    def as_dict(self) -> dict[str, Any]:
        return {"status": self.status, "reason": self.reason, "original": self.original,
                "suggested": self.suggested, "provenance": self.provenance}


@dataclass
class TenancyAssessment:
    state: Optional[str] = None
    regime: Optional[str] = None
    findings: list[TenancyFinding] = field(default_factory=list)

    @property
    def needs_review(self) -> bool:
        return any(f.needs_review for f in self.findings)

    def as_dict(self) -> dict[str, Any]:
        return {"state": self.state, "regime": self.regime,
                "findings": [f.as_dict() for f in self.findings],
                "needs_review": self.needs_review}


# ---------------------------------------------------------------------------
# What the Transfer of Property Act does, and does not, do here
# ---------------------------------------------------------------------------

#: ⚠️ Only one of these is a defect, and the other three are here so that it
#: cannot be reported as four. A rent-control statute reads with the general
#: law more often than it displaces it.
_TPA_IN_AN_EVICTION: dict[str, tuple[str, str]] = {
    "107": ("WRONG", "states the formalities by which a lease is made. It is not a "
                     "ground on which possession is recovered, so a petition is not "
                     "founded on it."),
    "106": ("FINE", "determines a tenancy by notice, in the absence of a contract, "
                    "local law or usage to the contrary. Determining the tenancy is "
                    "often a step towards possession, and where a rent-control Act "
                    "applies it is not by itself a ground for eviction."),
    "111": ("FINE", "states how a lease determines. A rent-control Act may read with "
                    "it rather than displace it."),
    "108": ("FINE", "states the rights and liabilities of the parties; clause (o) "
                    "states the lessee's obligation as to use. At least one State's "
                    "Act refers to it expressly in one of its own grounds."),
}


def assess(
    text: str,
    *,
    state: str | None = None,
    property_class: str | None = None,
    ground: str | None = None,
    regime: str | None = None,
    forum: str | None = None,
    exemption_facts: str = "",
) -> TenancyAssessment:
    """Which law governs this eviction, and whether the petition pleads under it."""
    code = normalise_state(state)
    held = regime_for(state)
    result = TenancyAssessment(state=code, regime=regime)
    given = str(state or "").strip().lower()

    # 1. No jurisdiction, no assertion. This is the finding, not a silence.
    if not code:
        pan = given in NOT_A_STATE
        result.findings.append(TenancyFinding(
            status=JURISDICTION_NOT_COLLECTED,
            reason=(
                ("This petition records its jurisdiction as pan-India, which rent "
                 "control cannot be: no central Act governs the eviction of a tenant, "
                 "so the governing law follows from the State the property is in. "
                 if pan else
                 "The State in which the property is situated has not been recorded. "
                 "Rent control is State legislation, so which Act applies, which "
                 "grounds it allows and which authority hears the matter all follow "
                 "from the property's location. ")
                + "Nothing about the provisions cited here was checked against a "
                "rent-control Act. Record the State to have them checked."
            ),
        ))
    elif held is None:
        result.findings.append(TenancyFinding(
            status=REGIME_NOT_HELD,
            reason=(
                f"No rent-control legislation is on record for this jurisdiction "
                f"({code}). ⛔ That is not a finding that the jurisdiction has none -- "
                "almost every State and Union Territory has a rent-control Act, and this "
                "product holds two. The provisions cited in this petition were "
                "therefore not checked against the governing Act."
            ),
        ))
    else:
        result.findings.append(TenancyFinding(
            status=(REGIME_POSSIBLE if property_class not in held.classes
                    else VERIFIED_REGIME),
            reason=(
                f"{held.statute} is the rent-control legislation on record for "
                f"{held.label}. {held.exemptions} "
                + (f"Whether it covers {PROPERTY_CLASSES.get(property_class, 'these')} "
                   "premises was not established. "
                   if property_class not in held.classes else "")
                + f"The matter is heard by: {held.forum}. {held.procedure}"
            ),
            provenance=held.provenance.as_dict(),
        ))
        result.findings.extend(_ground_findings(held, ground, text))

    # 2. The Transfer of Property Act, told apart from itself.
    result.findings.extend(_tpa_findings(text, held))

    # 3. The forum, which the document title does not settle.
    if forum and prov.resolve_forum(forum) is None:
        result.findings.append(TenancyFinding(
            status=FORUM_UNRESOLVED,
            reason=(
                "The authority before which this petition is filed could not be read "
                "from the court named. Whether a Rent Controller, a designated court or "
                "a civil court has jurisdiction follows from the applicable Act and the "
                "property's location, not from the document's title."
            ),
        ))
    return result


def _ground_findings(held: RentRegime, ground: str | None,
                     text: str) -> list[TenancyFinding]:
    if not ground:
        return [TenancyFinding(
            status=NEEDS_LEGAL_VERIFICATION,
            reason=(
                "No ground of eviction has been recorded, so the provision this "
                f"petition should plead under {held.statute} could not be identified."
            ),
            provenance=held.provenance.as_dict(),
        )]
    section = held.grounds.get(ground)
    if not section:
        return [TenancyFinding(
            status=NEEDS_LEGAL_VERIFICATION,
            reason=(
                f"The ground recorded is '{EVICTION_GROUNDS.get(ground, ground)}'. "
                f"{held.statute} is the governing Act, and the provision for this ground "
                "under it is not on record. ⛔ It has not been taken from another "
                "State's Act, because similar wording in two Acts is not the same "
                "provision."
            ),
            provenance=held.provenance.as_dict(),
        )]
    pleaded = f"section {section} of the {held.statute}"
    if section in text or f"{held.citation}" in text:
        return [TenancyFinding(
            status=VERIFIED_GROUND, original=pleaded,
            reason=(
                f"The ground recorded is '{EVICTION_GROUNDS.get(ground, ground)}', and "
                f"the provision on record for it in {held.label} is section {section}. "
                f"{held.procedure} Confirm it against the Act before filing."
            ),
            provenance=held.provenance.as_dict(),
        )]
    return [TenancyFinding(
        status=WRONG_PROVISION, original="", suggested=pleaded,
        reason=(
            f"This petition pleads '{EVICTION_GROUNDS.get(ground, ground)}' in "
            f"{held.label}, where the provision on record for that ground is section "
            f"{section} of the {held.statute}, and the petition does not cite it. "
            "Check which provision it is founded on."
        ),
        provenance=held.provenance.as_dict(),
    )]


def _tpa_findings(text: str, held: Optional[RentRegime]) -> list[TenancyFinding]:
    from Backend.drafting import statutory

    out: list[TenancyFinding] = []
    for ref in statutory.extract_references(text):
        if ref.statute != "TPA":
            continue
        base = ref.section.split("(", 1)[0]
        verdict = _TPA_IN_AN_EVICTION.get(base)
        if verdict is None:
            continue
        kind, what = verdict
        if kind == "WRONG":
            out.append(TenancyFinding(
                status=WRONG_PROVISION, original=ref.raw,
                reason=(
                    f"Section {ref.section} of the Transfer of Property Act {what}"
                    + (f" The ground pleaded comes from {held.statute}."
                       if held else
                       " Which Act supplies the ground depends on where the property is.")
                ),
                provenance=prov.PROVISIONS[("TPA", "107")].provenance.as_dict(),
            ))
        else:
            out.append(TenancyFinding(
                status=VERIFIED_GENERAL_LAW, original=ref.raw,
                reason=(
                    f"Section {ref.section} of the Transfer of Property Act {what} "
                    "It is not flagged merely because a rent-control Act also applies."
                ),
            ))
    return out
