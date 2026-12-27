"""Finding D1's own table, row by row, against the checker.

Not a battery suite -- a measurement of one finding, kept so the figure can be
re-taken. Needs no model and no server.

Usage (from E:\\madhav-ai):
    PYTHONIOENCODING=utf-8 PYTHONUTF8=1 Backend/.venv/Scripts/python.exe Backend/scratchpad/d1_rows.py
"""
import sys

sys.path.insert(0, ".")

from Backend.drafting import statutory as st  # noqa: E402
from Backend.drafting import notices as nt  # noqa: E402
from Backend.drafting import tenancy as tn  # noqa: E402

FLAGGED = {st.MISMATCH, st.POSSIBLE_MISMATCH, st.ROLE_ERROR}

#: Two of D1's rows are about documents that rest on no founding provision --
#: a notice and an eviction petition -- so they are answered by the notice-basis
#: and rent-control resolvers rather than by the section comparison. Those
#: resolvers report their own states, and these are the ones that mean "wrong".
FLAGGED_BASIS = {
    nt.PROVISION_MISDESCRIBED, nt.REQUIREMENT_MAY_BE_UNMET,
    tn.WRONG_PROVISION, tn.WRONG_GROUND, tn.WRONG_TERRITORY,
}

#: What the form would have collected for the two rows that need it. ⚠️ The
#: eviction row needs the STATE, and supplying it is the entire difference
#: between a petition that can be checked and one that cannot.
FACTS: dict[str, dict[str, object]] = {
    "eviction_petition": {
        "property_state": "DL",
        "property_class": tn.RESIDENTIAL,
        "eviction_ground": tn.BONA_FIDE_REQUIREMENT,
    },
    "legal_notice": {"notice_category": nt.PAYMENT_DEMAND},
}

# (template, forum, the text the draft wrote, what the lawyer said is wrong)
#
# ⚠️ The forum is part of the row because three of these templates are founded
# on a provision that DEPENDS on the forum, and the drafting form collects the
# court. Running them with no forum, as this script did until 27 Dec 2026,
# measured the checker against a question it was never given the facts to
# answer -- which understated it.
ROWS = [
    ("bail_default", "Court of the Chief Judicial Magistrate",
     "Application under Section 43A of the Code of Criminal Procedure, 1973",
     "no such section; should be 167(2)"),
    ("bail_temporary", "Court of Session",
     "Application under Section 436A(2) of the BNSS",
     "no such section; the equivalent is 479"),
    ("bail_medical", "Court of Session",
     "bail under Section 318(4) of the BNS",
     "that is the offence charged, not a power to grant bail"),
    ("discharge_application", "Court of Session",
     "discharge under Section 303(2) of the BNS",
     "303(2) is murder; the case is theft"),
    ("divorce_contested", "Family Court",
     "petition under Section 13(1)(iia) of the Hindu Marriage Act, 1955",
     "cruelty is 13(1)(ia)"),
    ("divorce_contested", "Family Court",
     "petition under Section 30 of the Hindu Marriage Act, 1955",
     "not a divorce provision at all"),
    ("consumer_complaint", "District Consumer Disputes Redressal Commission",
     "complaint under Section 14 of the Consumer Protection Act, 2019",
     "that concerns the central authority; a complaint is under 35"),
    ("eviction_petition", "Court of the Rent Controller",
     "petition under Section 107 of the Transfer of Property Act, 1882",
     "about how leases are made, not a ground for eviction"),
    ("legal_notice", None,
     "notice under Section 72 of the Indian Contract Act, 1872",
     "about money paid by mistake"),
    ("criminal_appeal", "High Court",
     "appeal under Section 105 of the Code of Criminal Procedure, 1973",
     "gives no right of appeal"),
]

# Citations that are CORRECT and must not be flagged. A checker that flags
# everything is no better than one that flags nothing, and this half is what
# tells the two apart.
CLEAN = [
    ("bail_default", "Court of the Chief Judicial Magistrate",
     "Application under Section 167(2) of the Code of Criminal Procedure, 1973",
     "the right provision, in the legacy code"),
    ("bail_default", "Court of the Chief Judicial Magistrate",
     "Application under Section 187(3) of the BNSS",
     "the right provision, in the current code"),
    ("divorce_contested", "Family Court",
     "petition under Section 13(1)(ia) of the Hindu Marriage Act, 1955",
     "cruelty, the correct sub-clause"),
    ("consumer_complaint", "District Consumer Disputes Redressal Commission",
     "complaint under Section 35 of the Consumer Protection Act, 2019",
     "the right provision"),
    ("bail_default", "Court of the Chief Judicial Magistrate",
     "the accused is charged under Section 302 IPC",
     "the offence charged -- a penal section in a procedural document"),
    ("bail_anticipatory", "High Court",
     "Application under Section 482 of the BNSS",
     "already declared before this phase"),
    # Added 27 Dec 2026. A mixed-code document is legitimate, and the role model
    # has to accept it rather than merely tolerate it by accident.
    ("bail_regular", "Court of Session",
     "Application under Section 483 of the BNSS for bail in FIR No. 112 of 2019 "
     "registered under Section 302 of the Indian Penal Code",
     "both references correct, in two different enactments"),
    ("criminal_complaint", None,
     "complaint under Section 138 of the Negotiable Instruments Act, 1881",
     "a complaint IS founded on the offence complained of"),
    ("discharge_application", "Court of Session",
     "discharge under Section 250 of the BNSS",
     "the discharge power before a Court of Session"),
    ("criminal_appeal", "High Court",
     "appeal under Section 415 of the BNSS",
     "the appeal power from a conviction"),
    ("revision_petition_criminal", "High Court",
     "revision under Section 438 of the BNSS read with Section 442",
     "the revisional route before the High Court"),
    ("bail_medical", "Court of Session",
     "Application under Section 483 of the BNSS for bail on medical grounds",
     "medical grounds pleaded under the ordinary bail power"),
]


def verdict(template: str, text: str, forum: str | None) -> tuple[str, str]:
    res = st.validate(text, template_key=template, regime=st.REGIME_UNKNOWN, forum=forum,
                      facts=FACTS.get(template))
    # A basis finding outranks a section finding for the two document types that
    # have no founding provision: "this notice misdescribes what section 72
    # does" is the answer, and "no record of this provision is held" is not.
    for block in (res.notice, res.tenancy):
        for finding in (block or {}).get("findings", []):
            if finding.get("status") in FLAGGED_BASIS:
                return (str(finding["status"]), str(finding.get("reason", "")))
    if not res.findings:
        if res.notice or res.tenancy:
            return ("BASIS CHECKED", "")
        return ("NOT EXTRACTED", "")
    f = res.findings[0]
    return (f.status, f.reason)


def main() -> int:
    print("D1: citations the lawyer reported as wrong\n")
    caught = 0
    for template, forum, text, why in ROWS:
        status, _ = verdict(template, text, forum)
        hit = status in FLAGGED or status in FLAGGED_BASIS
        caught += hit
        print(f"  [{'FLAGGED' if hit else status:^13}] {template:<22} {why}")

    print(f"\n  {caught} of {len(ROWS)} flagged\n")
    print("Citations that are correct and must NOT be flagged\n")
    false_pos = 0
    for template, forum, text, why in CLEAN:
        status, _ = verdict(template, text, forum)
        bad = status in FLAGGED or status in FLAGGED_BASIS
        false_pos += bad
        print(f"  [{'FALSE FLAG' if bad else status:^13}] {template:<22} {why}")
    print(f"\n  {false_pos} false flags of {len(CLEAN)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
