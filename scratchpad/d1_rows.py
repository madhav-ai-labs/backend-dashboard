"""Finding D1's own table, row by row, against the checker.

Not a battery suite -- a measurement of one finding, kept so the figure can be
re-taken. Needs no model and no server.

Usage (from E:\\madhav-ai):
    PYTHONIOENCODING=utf-8 PYTHONUTF8=1 Backend/.venv/Scripts/python.exe Backend/scratchpad/d1_rows.py
"""
import sys

sys.path.insert(0, ".")

from Backend.drafting import statutory as st  # noqa: E402

FLAGGED = {st.MISMATCH, st.POSSIBLE_MISMATCH}

# (template, the text the draft wrote, what the lawyer said is wrong with it)
ROWS = [
    ("bail_default", "Application under Section 43A of the Code of Criminal Procedure, 1973",
     "no such section; should be 167(2)"),
    ("bail_temporary", "Application under Section 436A(2) of the BNSS",
     "no such section; the equivalent is 479"),
    ("bail_medical", "bail under Section 318(4) of the BNS",
     "that is the offence charged, not a power to grant bail"),
    ("discharge_application", "discharge under Section 303(2) of the BNS",
     "303(2) is murder; the case is theft"),
    ("divorce_contested", "petition under Section 13(1)(iia) of the Hindu Marriage Act, 1955",
     "cruelty is 13(1)(ia)"),
    ("divorce_contested", "petition under Section 30 of the Hindu Marriage Act, 1955",
     "not a divorce provision at all"),
    ("consumer_complaint", "complaint under Section 14 of the Consumer Protection Act, 2019",
     "that concerns the central authority; a complaint is under 35"),
    ("eviction_petition", "petition under Section 107 of the Transfer of Property Act, 1882",
     "about how leases are made, not a ground for eviction"),
    ("legal_notice", "notice under Section 72 of the Indian Contract Act, 1872",
     "about money paid by mistake"),
    ("criminal_appeal", "appeal under Section 105 of the Code of Criminal Procedure, 1973",
     "gives no right of appeal"),
]

# Citations that are CORRECT and must not be flagged. A checker that flags
# everything is no better than one that flags nothing, and this half is what
# tells the two apart.
CLEAN = [
    ("bail_default", "Application under Section 167(2) of the Code of Criminal Procedure, 1973",
     "the right provision, in the legacy code"),
    ("bail_default", "Application under Section 187(3) of the BNSS",
     "the right provision, in the current code"),
    ("divorce_contested", "petition under Section 13(1)(ia) of the Hindu Marriage Act, 1955",
     "cruelty, the correct sub-clause"),
    ("consumer_complaint", "complaint under Section 35 of the Consumer Protection Act, 2019",
     "the right provision"),
    ("bail_default", "the accused is charged under Section 302 IPC",
     "the offence charged -- a penal section in a procedural document"),
    ("bail_anticipatory", "Application under Section 482 of the BNSS",
     "already declared before this phase"),
]


def verdict(template: str, text: str) -> tuple[str, str]:
    res = st.validate(text, template_key=template, regime=st.REGIME_UNKNOWN)
    if not res.findings:
        return ("NOT EXTRACTED", "")
    f = res.findings[0]
    return (f.status, f.reason)


def main() -> int:
    print("D1: citations the lawyer reported as wrong\n")
    caught = 0
    for template, text, why in ROWS:
        status, _ = verdict(template, text)
        hit = status in FLAGGED
        caught += hit
        print(f"  [{'FLAGGED' if hit else status:^13}] {template:<22} {why}")

    print(f"\n  {caught} of {len(ROWS)} flagged\n")
    print("Citations that are correct and must NOT be flagged\n")
    false_pos = 0
    for template, text, why in CLEAN:
        status, _ = verdict(template, text)
        bad = status in FLAGGED
        false_pos += bad
        print(f"  [{'FALSE FLAG' if bad else status:^13}] {template:<22} {why}")
    print(f"\n  {false_pos} false flags of {len(CLEAN)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
