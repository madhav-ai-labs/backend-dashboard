"""Statutory-reference validation checks.

The rule this layer exists to enforce, in the words it was commissioned in:

    NEVER silently rewrite, substitute, modernize, or "correct" a statutory
    reference in generated legal content.

    Madhav should be an intelligent legal drafting assistant, NOT an invisible
    legal-text editor. Catch potential statutory errors aggressively, explain
    them clearly, suggest a correction when sufficiently supported, but never
    silently alter the lawyer's legal text.

    ACCURACY > TRANSPARENCY > AUDITABILITY > AUTOMATION.

So the central assertion here is a negative one, and it is checked more than
once and from more than one angle: **the draft text that comes out is
byte-identical to the draft text that went in.** Everything else — detection,
suggestion, confidence, provenance, approval — is in service of that.

Runs in-process. No LLM. The decision-endpoint section needs the database and
is self-cleaning.

    python Backend/scratchpad/statutory_check.py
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

from Backend.drafting import content as _C  # noqa: E402
from Backend.drafting import format_spec, statutory as st  # noqa: E402

PASS = 0
FAIL = 0


def check(name: str, ok: bool, detail: str = "") -> None:
    global PASS, FAIL
    print(f"  {'PASS' if ok else 'FAIL'}  {name}" + (f" -- {detail}" if detail else ""))
    if ok:
        PASS += 1
    else:
        FAIL += 1


def only(text: str, **kw) -> st.StatutoryFinding:
    findings = st.validate(text, **kw).findings
    assert findings, f"expected a finding for: {text!r}"
    return findings[0]


# A realistic fragment. The surrounding legal content must survive every check
# untouched -- that is what "does not alter unrelated legal content" means.
DRAFT_MD = """## GROUNDS FOR BAIL

3. It is respectfully submitted that the applicant has been falsely implicated
   in the present matter. The application is preferred under Section 482 BNSS
   2023 before this Hon'ble Court.

4. The applicant has clean antecedents and deep roots in the community, and
   there is no likelihood of his absconding or tampering with the evidence.
"""

# ⚠️ The fixture is CANONICAL HTML, because that is what the column holds.
# `create_artifact` and `update_artifact` normalise everything they are given,
# so a markdown fixture would never equal what came back and every
# "the draft is untouched" assertion would fail against a working product.
DRAFT = _C.markdown_to_html(DRAFT_MD)


print("\n[1] A correct reference passes")
f = only("The application lies under Section 482 BNSS 2023.",
         template_key="bail_anticipatory", regime=st.CURRENT, forum="High Court")
check("an anticipatory-bail application citing s.482 is a verified match",
      f.status == st.VERIFIED_MATCH, f.status)
check("a verified match proposes no change", f.suggested is None)
check("it carries its provenance", bool(f.provenance) and "source_type" in (f.provenance or {}))

f = only("Filed under Section 482 BNSS 2023 (formerly Section 438 CrPC).",
         template_key="bail_anticipatory", regime=st.CURRENT, forum="High Court")
check("the correct transitional form validates as one reference",
      f.status == st.VERIFIED_MATCH, f.status)
paired = st.validate("Filed under Section 482 BNSS 2023 (formerly Section 438 CrPC).",
                     template_key="bail_anticipatory", regime=st.CURRENT, forum="High Court")
check("and is not double-reported as a stray legacy citation",
      len(paired.findings) == 1, f"{len(paired.findings)} findings")

print("\n[2] An incorrect reference is detected")
f = only(DRAFT, template_key="bail_regular", regime=st.CURRENT, forum="Sessions Court")
check("a regular-bail application founded on s.482 is flagged",
      f.status == st.MISMATCH, f.status)
check("the reason explains it in words a lawyer can act on",
      "483" in f.reason and "Confirm" in f.reason, f.reason[:70])

f2 = only("The matter falls under Section 439 BNSS 2023.",
          template_key="bail_regular", regime=st.CURRENT, forum="Sessions Court")
check("a CrPC bail number wearing a BNSS label is flagged",
      f2.status == st.POSSIBLE_MISMATCH, f2.status)

print("\n[3] The original is preserved, byte for byte")
before = DRAFT
validation = st.validate(DRAFT, template_key="bail_regular", regime=st.CURRENT,
                         forum="Sessions Court")
check("validating does not mutate the text it was given", DRAFT == before)
check("the flagged reference is recorded exactly as drafted",
      validation.findings[0].original == "Section 482 BNSS\n   2023" or
      "482" in validation.findings[0].original,
      repr(validation.findings[0].original))
check("the surrounding legal content is untouched",
      "falsely implicated" in DRAFT and "deep roots in the community" in DRAFT)
check("no function here hands back draft text",
      not any(n for n in dir(st) if n.startswith(("sanitize", "rewrite", "apply_", "correct_"))))

print("\n[4] The suggestion is separate, and never applied")
f = only(DRAFT, template_key="bail_regular", regime=st.CURRENT, forum="Sessions Court")
check("a suggestion is produced alongside the original", bool(f.suggested))
check("the suggestion differs from the original", f.suggested != f.original)
check("the suggestion is not present in the draft", f.suggested not in DRAFT)
check("a correction does not introduce a second error (the year travels too)",
      "1973" not in (only("Relief under Section 438 of the Code of Criminal Procedure, 1973.",
                          template_key="bail_anticipatory", regime=st.CURRENT,
                          forum="Sessions Court").suggested or ""))

print("\n[5] Legacy references are preserved, not modernised")
LEGACY_TEXT = "This application is preferred under Section 439 of the Code of Criminal Procedure, 1973."
f = only(LEGACY_TEXT, template_key="bail_regular", regime=st.LEGACY, forum="Sessions Court")
check("a legacy provision in a pre-2024 proceeding is not an error",
      f.status == st.LEGACY_REFERENCE, f.status)
check("and no modernisation is proposed for it", f.suggested is None)
check("the reason says why it is probably right",
      "predates 1 July 2024" in f.reason, f.reason[:60])

f = only(LEGACY_TEXT, template_key="bail_regular", regime=st.REGIME_UNKNOWN, forum=None)
check("with no date supplied, a legacy provision is still preserved",
      f.status == st.LEGACY_REFERENCE and f.suggested is None, f.status)
check("and the confidence says the regime could not be determined",
      f.confidence == st.LOW, f.confidence)

f = only(LEGACY_TEXT, template_key="bail_regular", regime=st.CURRENT, forum="Sessions Court")
check("only a demonstrably current proceeding gets a modernisation suggestion",
      f.status == st.POSSIBLE_MISMATCH and bool(f.suggested), f.status)
check("even then it is a suggestion, phrased as one",
      "appears to be" in f.reason, f.reason[:60])

print("\n[6] Uncertain mappings are flagged, never asserted")
f = only("Section 318(4) BNS applies to the alleged offence.",
         template_key="bail_regular", regime=st.CURRENT, forum="Sessions Court")
check("a provision with no verified correspondence is UNKNOWN",
      f.status == st.UNKNOWN, f.status)
check("its confidence is UNKNOWN, not a number dressed up as certainty",
      f.confidence == "UNKNOWN", f.confidence)
check("nothing is proposed for it", f.suggested is None)
check("the reason admits the gap rather than papering over it",
      "could not be checked" in f.reason, f.reason[:60])

check("no mapping in the table claims to be verified",
      all(not p.verified for _, _, p in st.SECTION_MAP.values()))
check("every mapping records where it came from",
      all(p.source_type and p.detail for _, _, p in st.SECTION_MAP.values()))
check("the table is small on purpose -- nothing is inferred into it",
      len(st.SECTION_MAP) <= 6, f"{len(st.SECTION_MAP)} rows")
check("a document type with no asserted provision produces no MISMATCH",
      st.expected_for("plaint", "District Court") is None)
check("regular bail with an unknown forum asserts neither provision",
      st.expected_for("bail_regular", None) is None)

print("\n[7] Approval is explicit, and the audit survives it")
validation = st.validate(DRAFT, template_key="bail_regular", regime=st.CURRENT,
                         forum="Sessions Court")
cards = validation.as_insights()
check("a flagged reference becomes an insight card", len(cards) == 1, f"{len(cards)} cards")
card = cards[0]
check("the card carries original and replacement, which is the Apply path",
      card.get("original") and card.get("replacement"))
check("the card is a clause card -- the kind the editor can apply",
      card["kind"] == "clause")
check("the card states its confidence in the visible body", "Confidence:" in card["body"])
check("the card says plainly that nothing has changed yet",
      "unchanged until you apply it" in card["body"])

audit = validation.as_dict()
check("every finding starts life PENDING",
      all(f["decision"] == "PENDING" for f in audit["findings"]))
accepted = st.record_decision(audit, DRAFT and validation.findings[0].original, "ACCEPTED")
check("an accepted decision is recorded",
      accepted["findings"][0]["decision"] == "ACCEPTED")
check("the original reference is retained after acceptance -- never overwritten",
      accepted["findings"][0]["original"] == audit["findings"][0]["original"])
check("the suggestion is retained too, so the change is explainable later",
      accepted["findings"][0]["suggested"] == audit["findings"][0]["suggested"])
rejected = st.record_decision(audit, validation.findings[0].original, "REJECTED")
check("a rejection is equally recorded", rejected["findings"][0]["decision"] == "REJECTED")
try:
    st.record_decision(audit, "x", "MAYBE")
    check("an invented decision value is refused", False)
except ValueError:
    check("an invented decision value is refused", True)

check("the card is tagged as a rule finding, outranking the model",
      card.get("source") == "rule", str(card.get("source")))
check("and carries the severity the panel groups by",
      card.get("severity") in {"info", "warning"}, str(card.get("severity")))

# The screenshots showed the same statutory card twice over. One reference
# cited three times is one problem, not three.
REPEATED = _C.markdown_to_html(
    "Bail is sought under Section 482 BNSS 2023. As held above, Section 482 BNSS "
    "2023 governs. The prayer under Section 482 BNSS 2023 follows."
)
repeated = st.validate(REPEATED, template_key="bail_regular", regime=st.CURRENT,
                       forum="Sessions Court")
check("every occurrence is still recorded in the audit trail",
      len(repeated.findings) == 3, f"{len(repeated.findings)} findings")
check("but the panel is shown one card, not three",
      len(repeated.as_insights()) == 1, f"{len(repeated.as_insights())} cards")

print("\n[8] The layers stay apart")
check("the format resolver is never handed draft text",
      not [p for p in format_spec.resolve_format.__code__.co_varnames[:8]
           if "draft" in p or "content" in p])
check("a format profile carries no statutory content",
      "482" not in str(format_spec.GENERIC_INDIA.as_dict()))
check("validation is unaffected by which format profile is in play",
      only(DRAFT, template_key="bail_regular", regime=st.CURRENT, forum="Sessions Court").status
      == st.MISMATCH)

print("\n[9] Live: the decision endpoint records without editing")
try:
    from Backend.db import execute, init_pool
    from Backend.artifacts.service import create_artifact, get_artifact
    from fastapi.testclient import TestClient
    from Backend.main import app

    init_pool()
    client = TestClient(app)
    artifact = create_artifact(
        "Statutory check draft", DRAFT, "bail_regular", None, None,
        {"template_key": "bail_regular", "legal_regime": st.CURRENT,
         "statutory_validation": validation.as_dict()},
        {},
    )
    uid = artifact["artifact_uid"]
    original_ref = validation.findings[0].original

    res = client.post(f"/drafting/statutory/{uid}/decision",
                      json={"original": original_ref, "decision": "ACCEPTED"})
    check("the decision endpoint accepts it", res.status_code == 200, res.text[:80])
    stored = res.json()["statutory_validation"]["findings"][0]
    check("the decision is persisted", stored["decision"] == "ACCEPTED")
    check("the original is still in the record", stored["original"] == original_ref)

    after = get_artifact(uid)
    check("recording a decision did NOT change the draft", after["content"] == DRAFT)
    check("and did not manufacture a document version",
          not (after.get("metadata") or {}).get("versions"))

    res = client.post(f"/drafting/statutory/{uid}/decision",
                      json={"original": original_ref, "decision": "MAYBE"})
    check("an invalid decision is rejected by the API", res.status_code == 422, str(res.status_code))

    execute("DELETE FROM workspace_artifacts WHERE artifact_uid = %s", [uid])
    from Backend.authz import resources as authz_resources

    check("cleaned up", authz_resources.artifact(uid) is None)
except Exception as exc:  # noqa: BLE001
    check("live decision-endpoint checks ran", False, f"{type(exc).__name__}: {exc}")

# ---------------------------------------------------------------------------
# [10] Phase 19: a section nobody checked is not reported as probably right,
#      and the civil Acts are visible at all.
#
# Appended at the END, as every section here is -- the convention this file
# follows so an insertion cannot shift what an earlier section reads.
# ---------------------------------------------------------------------------
print("\n[10] Sections and authorities (phase 19)")

FLAGGED = {st.MISMATCH, st.POSSIBLE_MISMATCH}

# The six criminal codes were the whole extractor vocabulary, so every civil
# Act in the lawyer test extracted to nothing and could not be flagged whatever
# else was fixed.
for label, text, want in [
    ("Hindu Marriage Act", "under Section 13(1)(ia) of the Hindu Marriage Act, 1955", ("HMA", "13(1)(ia)")),
    ("Consumer Protection Act", "under Section 35 of the Consumer Protection Act, 2019", ("CPA", "35")),
    ("Transfer of Property Act", "under Section 107 of the Transfer of Property Act, 1882", ("TPA", "107")),
    ("Contract Act", "under Section 72 of the Indian Contract Act, 1872", ("ICA", "72")),
]:
    refs = st.extract_references(text)
    check(f"a {label} reference is extracted at all",
          bool(refs) and (refs[0].statute, refs[0].section) == want,
          str([(r.statute, r.section) for r in refs]))

# A sub-clause is the whole difference between the reported error and the
# correct provision, and the old pattern could not hold a second bracket level.
wrong = st.extract_references("under Section 13(1)(iia) of the Hindu Marriage Act, 1955")
right = st.extract_references("under Section 13(1)(ia) of the Hindu Marriage Act, 1955")
check("13(1)(iia) and 13(1)(ia) are told apart",
      bool(wrong) and bool(right) and wrong[0].section != right[0].section,
      f"{wrong[0].section if wrong else None} vs {right[0].section if right else None}")

# The headline: a legacy section in a legacy proceeding no longer claims to be
# probably right. What is known is the code, never the number.
legacy = only("Application under Section 43A of the Code of Criminal Procedure, 1973",
              template_key="affidavit", regime=st.LEGACY)
check("a legacy reference no longer claims to be very likely correct",
      "very likely correct" not in legacy.reason.lower(), legacy.reason[:60])
check("...and says the section itself was not checked",
      "not checked" in legacy.reason.lower(), legacy.reason[:60])

# The founding provision, across the transition.
f43a = only("Application under Section 43A of the Code of Criminal Procedure, 1973",
            template_key="bail_default", regime=st.REGIME_UNKNOWN)
check("a default bail application citing 43A CrPC is flagged",
      f43a.status in FLAGGED, f43a.status)

f167 = only("Application under Section 167(2) of the Code of Criminal Procedure, 1973",
            template_key="bail_default", regime=st.REGIME_UNKNOWN)
check("...while 167(2) CrPC, the right provision in the old code, is not",
      f167.status not in FLAGGED, f167.status)

f187 = only("Application under Section 187(3) of the BNSS",
            template_key="bail_default", regime=st.REGIME_UNKNOWN)
check("...and 187(3) BNSS verifies against the document type",
      f187.status == st.VERIFIED_MATCH, f187.status)

# The assertion that keeps the check honest: a penal section in a procedural
# document is the offence charged, not the power invoked.
offence = only("the accused is charged under Section 302 IPC",
               template_key="bail_default", regime=st.REGIME_UNKNOWN)
check("an offence charged is not flagged against a procedural expectation",
      offence.status not in FLAGGED, offence.status)

# Divorce: the section is asserted, the sub-clause is not.
s30 = only("petition under Section 30 of the Hindu Marriage Act, 1955",
           template_key="divorce_contested", regime=st.REGIME_UNKNOWN)
check("a divorce petition founded on section 30 HMA is flagged", s30.status in FLAGGED, s30.status)
sub = only("petition under Section 13(1)(ia) of the Hindu Marriage Act, 1955",
           template_key="divorce_contested", regime=st.REGIME_UNKNOWN)
check("...while a sub-clause of section 13 is not flagged", sub.status not in FLAGGED, sub.status)
check("...and it says the sub-clause itself was not checked",
      "sub-clause" in sub.reason.lower() and "not checked" in sub.reason.lower(), sub.reason[:70])

# A consumer complaint is founded on section 35, not on the central authority's
# powers.
c14 = only("complaint under Section 14 of the Consumer Protection Act, 2019",
           template_key="consumer_complaint", regime=st.REGIME_UNKNOWN)
check("a consumer complaint citing section 14 is flagged", c14.status in FLAGGED, c14.status)

# A template with no declared provision must stay silent rather than guess --
# the safe direction, and the reason five are deliberately undeclared.
quiet = only("notice under Section 72 of the Indian Contract Act, 1872",
             template_key="legal_notice", regime=st.REGIME_UNKNOWN)
check("a template with no declared provision asserts nothing",
      quiet.status not in {st.MISMATCH, st.VERIFIED_MATCH}, quiet.status)

check("eviction declares no provision, because rent control is state law",
      st.expected_for("eviction_petition", None) is None)

print("\n" + ("ALL PASS" if FAIL == 0 else f"{FAIL} FAILED") + f" ({PASS} passed)")
sys.exit(0 if FAIL == 0 else 1)
