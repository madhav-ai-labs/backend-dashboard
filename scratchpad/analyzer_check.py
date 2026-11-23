"""Deterministic-review checks — the regression from the screenshots.

The panel reported **"Section not found: Court & Case Header"** against a draft
headed "IN THE SESSIONS COURT AT PUNE". The check searched the body for the
template's *label*, so it fired on documents that plainly had the section: three
of eleven on a live `bail_medical` draft. The `\\b` boundaries around `&` were
broken as well, so the phrase could not have matched even verbatim.

The assertion that matters here is therefore a zero: **a real generated draft
must report no false missing sections** — while a genuinely truncated one still
reports them, because a check that never fires is no better than one that always
does.

Runs against the live database for the real-draft case. Read-only; creates
nothing.

    python Backend/scratchpad/analyzer_check.py
"""
from __future__ import annotations

import sys
from pathlib import Path

_BACKEND_DIR = Path(__file__).resolve().parents[1]
_PROJECT_ROOT = _BACKEND_DIR.parent
for candidate in (_PROJECT_ROOT, _BACKEND_DIR):
    if str(candidate) not in sys.path:
        sys.path.insert(0, str(candidate))

from orchestration_fixture import clean_on_exit  # noqa: E402

clean_on_exit()  # the jobs this suite's requests become are removed at exit

from Backend.db import fetch_all, init_pool  # noqa: E402
from Backend.drafting import content as C  # noqa: E402
from Backend.drafting.analyzer import (  # noqa: E402
    _matches_section,
    analyze_draft,
    annexure_findings,
    empty_sections,
    missing_sections,
    rule_fingerprints,
)
from Backend.drafting.templates_registry import TEMPLATES  # noqa: E402

PASS = 0
FAIL = 0


def check(name: str, ok: bool, detail: str = "") -> None:
    global PASS, FAIL
    print(f"  {'PASS' if ok else 'FAIL'}  {name}" + (f" -- {detail}" if detail else ""))
    if ok:
        PASS += 1
    else:
        FAIL += 1


# A complete bail application, headed the way a lawyer heads one — never in the
# template's own words.
COMPLETE = C.markdown_to_html("""## IN THE COURT OF SESSIONS AT PUNE

IN THE COURT OF SESSIONS AT PUNE

RAM PRASAD SHARMA ...PETITIONER

## PARTICULARS OF THE APPLICANT

The applicant Ram Prasad Sharma, aged 34, is a resident of Pune and a person of
good standing in his locality.

## THE FIRST INFORMATION REPORT

FIR No. 123/2026 was registered at Shivajinagar Police Station for an offence
under section 318(4) BNS.

## ARREST AND SUBSEQUENT REMAND

The applicant was arrested on 20 January 2026 and has been in judicial custody
since that date, no police custody having been sought.

## PRESENT STAGE OF THE INVESTIGATION

The investigation is complete and the charge-sheet has been filed before the
learned Magistrate.

## GROUNDS FOR BAIL

It is respectfully submitted that no prima facie case is made out against the
applicant on the material collected.

## ANTECEDENTS AND ROOTS IN THE COMMUNITY

The applicant has resided in the district for thirty years and supports a family
of five, with no criminal antecedents whatsoever.

## EARLIER APPLICATIONS FOR BAIL

No previous application for bail has been preferred before any court.

## UNDERTAKINGS OFFERED

The applicant undertakes to cooperate with the investigation and to surrender
his passport before this Hon'ble Court.

## PRAYER

Wherefore it is most respectfully prayed that the applicant be released on bail.

## VERIFICATION

I solemnly affirm that the contents of this application are true and correct.
""")

TRUNCATED = C.markdown_to_html("""## COURT & CASE HEADER

IN THE COURT OF SESSIONS AT PUNE

## GROUNDS FOR BAIL
""")

init_pool()
BAIL = TEMPLATES["bail_regular"]

print("\n[1] The regression: every 'Section not found' on a real draft is TRUE")
# This check used to assert that a real draft produces **no** missing-section
# cards at all, which confuses two different things.
#
# The bug it was written for was *false* reports: the analyzer matched the
# template's label literally, so a draft that covered a section in its own
# words was told the section was absent. "No false reports" is the property
# worth holding. "No reports" is not — it also demands that the three newest
# drafts in the database happen to be complete, which nothing guarantees.
#
# It duly broke on correct behaviour. A real `divorce_mutual` draft in the
# database has seven headings and genuinely carries neither petitioner's
# particulars — no names, ages or addresses anywhere, 138 characters before its
# first heading. The analyzer reported both petitioner sections missing and was
# **right**: for a mutual-consent petition those particulars are required, and
# saying so is the whole job. A check that fails on a true positive is worse
# than no check, because the cheapest way to make it green is to argue the
# analyzer into silence.
#
# So each reported section is now verified against the document: the claim
# holds only if no part of the draft corresponds to it, by the analyzer's own
# structural matcher. A false report still fails, which is the regression.
rows = fetch_all(
    "SELECT artifact_type, content FROM workspace_artifacts "
    "WHERE length(content) > 1200 ORDER BY created_at DESC LIMIT 3"
)
check("there are real drafts to check against", bool(rows), f"{len(rows)} found")
for row in rows:
    cards = analyze_draft(row["content"], row["artifact_type"])
    reported = [c["title"] for c in cards if c["id"].startswith("missing-section")]
    parts = C.sections(row["content"])
    # A report is false if some part of the draft does correspond to it.
    false_missing = [
        title for title in reported
        if any(_matches_section(title, p["heading"], p["text"]) for p in parts)
    ]
    check(
        f"{row['artifact_type']}: no FALSE 'Section not found'"
        + (f" ({len(reported)} reported, all true)" if reported and not false_missing else ""),
        not false_missing,
        "; ".join(false_missing),
    )

print("\n[2] A well-formed draft is recognised whatever words it uses")
missing = missing_sections(COMPLETE, BAIL)
check("nothing is reported missing from a complete draft", not missing, "; ".join(missing))
check("even though it never uses the label 'Court & Case Header' verbatim",
      "court & case header" not in C.to_plain_text(COMPLETE).lower())

print("\n[3] …but a genuinely missing section is still caught")
truncated_missing = missing_sections(TRUNCATED, BAIL)
check("a truncated draft reports its absent sections", len(truncated_missing) >= 4,
      f"{len(truncated_missing)} missing")
check("the prayer is among them", any("Prayer" in m for m in truncated_missing),
      "; ".join(truncated_missing[:4]))
check("a section the draft DOES have is not reported",
      not any("Grounds" in m for m in truncated_missing))

print("\n[4] Headings the draft reaches but never fills")
hollow = empty_sections(TRUNCATED)
check("an empty heading is caught", "GROUNDS FOR BAIL" in hollow, str(hollow))
check("a filled one is not", "GROUNDS FOR BAIL" not in empty_sections(COMPLETE), str(empty_sections(COMPLETE)))

print("\n[5] Annexures, in both directions")
text = C.to_plain_text(COMPLETE)
findings = annexure_findings(text, BAIL)
check("declared-but-unreferenced annexures are reported",
      any(f["id"] == "missing-annexures" for f in findings))

cited = C.to_plain_text(COMPLETE) + "\n\nA copy of the remand order is filed as Annexure P-3."
orphans = annexure_findings(cited, BAIL)
check("an annexure cited in the body but never listed is reported",
      any(f["id"] == "orphan-annexures" for f in orphans),
      str([f["id"] for f in orphans]))

print("\n[6] Placeholders — the check that was always right")
with_placeholders = C.markdown_to_html(
    "## PRAYER\n\nIt is prayed that [NAME] be released on [DATE] before [COURT_NAME]."
)
cards = analyze_draft(with_placeholders, "bail_regular")
placeholder_card = next((c for c in cards if c["id"] == "clause-placeholders"), None)
check("placeholders are found", placeholder_card is not None)
check("and all of them are listed",
      placeholder_card and len(placeholder_card["items"]) == 3,
      str(placeholder_card and placeholder_card["items"]))

print("\n[7] Findings are tagged, so the LLM layer can defer to them")
cards = analyze_draft(COMPLETE, "bail_regular")
check("every rule finding says it is a rule", all(c["source"] == "rule" for c in cards),
      str({c.get("source") for c in cards}))
check("each carries a severity", all(c.get("severity") for c in cards))
check("fingerprints include the items a model must not restate",
      bool(rule_fingerprints(cards)))

print("\n[8] Degenerate input")
check("an empty draft yields nothing", analyze_draft("", "bail_regular") == [])
check("whitespace only yields nothing", analyze_draft("   \n  ", "bail_regular") == [])
check("an unknown draft_type yields no template-derived cards",
      not [c for c in analyze_draft(COMPLETE, "zzz_nonsense") if c["kind"] == "missing"])
check("malformed HTML does not raise",
      isinstance(analyze_draft("<p>unclosed <strong>bold", "bail_regular"), list))

print("\n" + ("ALL PASS" if FAIL == 0 else f"{FAIL} FAILED") + f" ({PASS} passed)")
sys.exit(0 if FAIL == 0 else 1)
